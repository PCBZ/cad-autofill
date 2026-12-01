"""Find and confirm Candata controls listed in config/header_fields.toml (issue #26).

Read-only: every function here only reads control properties (name, control type,
position); none of them clicks or types (`click_input`, `type_keys`, `set_edit_text`
are never called). This module is both the startup self-check that `rpa_filler`
will run before its first action, and the single place later issues (#23-#25)
reuse to locate a field's control(s), so the matching logic lives here once.

A "view" is any object with `.name`, `.control_type`, `.children()`, `.parent()`
and `.rectangle()` (a `(left, top, right, bottom)` tuple, or `None`). Tests build
a small fake tree from these; `PywinautoView` adapts a real pywinauto control to
the same interface, importing pywinauto lazily so this module, and everything
except `PywinautoView` itself, loads without it installed.
"""

import tomllib
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

SCHEMA_VERSION = 1


class ConfigError(RuntimeError):
    """Raised when config/header_fields.toml fails to parse or validate."""


class FieldCheckError(RuntimeError):
    """Raised by `self_check` when a field is missing, ambiguous, or names a
    relation this module does not implement."""


class View(Protocol):
    name: str
    control_type: str

    def children(self) -> Iterable["View"]: ...
    def parent(self) -> "View | None": ...
    def rectangle(self) -> tuple[int, int, int, int] | None: ...


# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------


def load_config(path: Path) -> dict:
    """Read and validate `path` (config/header_fields.toml).

    Raises `ConfigError` with a clear message if `[meta] schema_version` is not
    `SCHEMA_VERSION`, or if a non-deferred field has none of `locator`,
    `candidate` or `targets`. Fields with `strategy = "deferred"` are exempt:
    they are skipped everywhere else in this module too.
    """
    with path.open("rb") as fh:
        config = tomllib.load(fh)
    version = config.get("meta", {}).get("schema_version")
    if version != SCHEMA_VERSION:
        raise ConfigError(
            f"{path}: [meta] schema_version is {version!r}, this code expects {SCHEMA_VERSION}"
        )
    for name, field in config.items():
        if name == "meta" or field.get("strategy") == "deferred":
            continue
        if not any(key in field for key in ("locator", "candidate", "targets")):
            raise ConfigError(f"{path}: field {name!r} has neither locator, candidate nor targets")
    return config


# --------------------------------------------------------------------------
# Tree walking and plain locator matching
# --------------------------------------------------------------------------


def walk(root: View) -> Iterable[View]:
    """Every descendant of `root` (root itself excluded), depth-first."""
    stack = list(reversed(list(root.children())))
    while stack:
        ctrl = stack.pop()
        yield ctrl
        stack.extend(reversed(list(ctrl.children())))


def find_by_name_and_type(root: View, name: str, control_type: str) -> list[View]:
    """Every descendant of `root` with exactly this name and control type.

    Exact match only: a label that merely contains `name`, or a numeric
    AutomationId, is never used as a selector (`config/header_fields.toml`'s
    own `[meta]` notes explain why).
    """
    return [c for c in walk(root) if c.control_type == control_type and c.name == name]


def _classify(count: int, expected: int) -> str:
    if count == expected:
        return "found"
    return "missing" if count < expected else "ambiguous"


# --------------------------------------------------------------------------
# Candidate relations: one function per `relation` name used in the config
# --------------------------------------------------------------------------

RelationFn = Callable[[View, dict], list[View]]


def _next_sibling_after_label(root: View, candidate: dict) -> View | None:
    """The sibling immediately after the label, in its container's own child
    order -- Candata lays out each field as a label immediately followed by its
    value (an Edit directly, or a wrapper Pane around the real value control(s)).
    Position in the list, not screen geometry: a row can hold two label/value
    pairs side by side (e.g. Port and, further right, Port of Exit), and the
    nearer-seeming one by coordinates is not necessarily this field's own: list
    order is what Candata itself groups a label with its value by.

    Requires exactly one label match anywhere under `root`, found together with
    its container's children in the same pass (so this never depends on two
    separate control objects, from two separate reads, meaning "the same
    control" without a shared identity to compare). Returns None if that is not
    the case, or if the label has no next sibling -- callers then report
    "missing" rather than guessing.
    """
    label_name = candidate["label"]
    label_type = candidate.get("label_type", "Text")
    found: list[View | None] = []
    for ctrl in [root, *walk(root)]:
        siblings = list(ctrl.children())
        for i, child in enumerate(siblings):
            if child.control_type == label_type and child.name == label_name:
                found.append(siblings[i + 1] if i + 1 < len(siblings) else None)
    if len(found) != 1:
        return None
    return found[0]


def _matches_in(value: View, control_type: str) -> list[View]:
    """`value` itself if it already has `control_type`, plus every matching
    descendant -- covers both a label's value being the control directly, and
    it being nested one or more levels inside a wrapper Pane."""
    pool = [value, *walk(value)]
    return [c for c in pool if c.control_type == control_type]


def same_row_right_in_field_container(root: View, candidate: dict) -> list[View]:
    """The label's value (e.g. Carrier, Port, Weight: a blank-named Edit beside
    a Text label, usually nested in a wrapper Pane rather than the label's
    direct sibling)."""
    value = _next_sibling_after_label(root, candidate)
    if value is None:
        return []
    return _matches_in(value, candidate["control_type"])


def direct_edit_child_of_container_following_label(root: View, candidate: dict) -> list[View]:
    """A direct child of the label's value pane (e.g. packages: the quantity
    Edit directly in the "Count" field's value pane, not the nested
    packaging-code Edit beside it in the same pane)."""
    pane = _next_sibling_after_label(root, candidate)
    if pane is None:
        return []
    return [c for c in pane.children() if c.control_type == candidate["control_type"]]


def nested_packaging_edit_in_count_container(root: View, candidate: dict) -> list[View]:
    """An Edit nested inside one of the label's value pane's children (e.g.
    package_type: the packaging-code Edit nested beside the quantity Edit, in
    the same "Count" field's value pane)."""
    pane = _next_sibling_after_label(root, candidate)
    if pane is None:
        return []
    results = []
    for direct_child in pane.children():
        results.extend(c for c in walk(direct_child) if c.control_type == candidate["control_type"])
    return results


def edit_in_container_following_label(root: View, candidate: dict) -> list[View]:
    """Any Edit inside the label's value pane, at an unknown depth (e.g.
    currency: an unnamed Edit beside the Currency label)."""
    pane = _next_sibling_after_label(root, candidate)
    if pane is None:
        return []
    return _matches_in(pane, candidate["control_type"])


def date_and_time_in_labeled_container(root: View, candidate: dict) -> list[View]:
    """The two controls (date and time) in the label's value (e.g. ETA Date:
    adjacent date and time inputs, nested in a wrapper Pane); exactly two are
    expected."""
    value = _next_sibling_after_label(root, candidate)
    if value is None:
        return []
    return _matches_in(value, candidate["control_type"])


RELATIONS: dict[str, RelationFn] = {
    "same_row_right_in_field_container": same_row_right_in_field_container,
    "direct_edit_child_of_container_following_label": direct_edit_child_of_container_following_label,
    "nested_packaging_edit_in_count_container": nested_packaging_edit_in_count_container,
    "edit_in_container_following_label": edit_in_container_following_label,
    "date_and_time_in_labeled_container": date_and_time_in_labeled_container,
}

# How many controls a relation should resolve to when it succeeds.
_RELATION_EXPECTED_COUNT: dict[str, int] = {"date_and_time_in_labeled_container": 2}


# --------------------------------------------------------------------------
# Per-field and per-screen checks
# --------------------------------------------------------------------------


@dataclass
class FieldResult:
    field: str
    screen: str
    status: str  # "found", "missing", "ambiguous", "unknown_relation", "skipped"
    detail: str  # locator/relation used, or the reason; never a field's value


def _match_field(root: View, field: dict) -> tuple[list[View], int, str]:
    """The matched control(s) for a `locator` or `candidate` field (not
    `targets`, which is a compound result `check_field` builds itself): the
    matches, how many are expected on success, and a description of the
    locator/relation used, for `FieldResult.detail` and error messages."""
    if "locator" in field:
        loc = field["locator"]
        matches = find_by_name_and_type(root, loc["title"], loc["control_type"])
        detail = f"locator title={loc['title']!r} control_type={loc['control_type']!r}"
        return matches, 1, detail

    candidate = field["candidate"]
    relation = candidate.get("relation")
    detail = f"candidate label={candidate.get('label')!r} relation={relation!r}"
    fn = RELATIONS.get(relation)
    if fn is None:
        return [], -1, detail  # -1: no expected count applies; caller reports unknown_relation
    return fn(root, candidate), _RELATION_EXPECTED_COUNT.get(relation, 1), detail


def check_field(root: View, name: str, field: dict, screen: str) -> FieldResult:
    """Resolve one field's control(s) under `root`. Never raises on a missing or
    ambiguous field: that is a `FieldResult`, not an error (see `self_check`)."""
    if field.get("strategy") == "deferred":
        return FieldResult(name, screen, "skipped", "deferred: not needed for now")

    if "targets" in field:
        parts = []
        for target in field["targets"]:
            matches = find_by_name_and_type(root, target["title"], target["control_type"])
            parts.append((target["part"], _classify(len(matches), 1)))
        if all(status == "found" for _, status in parts):
            overall = "found"
        elif any(status == "missing" for _, status in parts):
            overall = "missing"
        else:
            overall = "ambiguous"
        detail = "; ".join(f"{part}: {status}" for part, status in parts)
        return FieldResult(name, screen, overall, detail)

    if "locator" in field or "candidate" in field:
        matches, expected, detail = _match_field(root, field)
        if expected < 0:
            return FieldResult(name, screen, "unknown_relation", detail)
        return FieldResult(name, screen, _classify(len(matches), expected), detail)

    # load_config already rejects a non-deferred field with none of these.
    raise ConfigError(f"field {name!r} has neither locator, candidate nor targets")


def resolve_control(root: View, name: str, field: dict) -> View:
    """The single control for a `locator` or `candidate` field expected to
    resolve to exactly one control (not `targets`, several controls; not a
    `date_and_time`-style relation expecting two -- callers needing those
    build their own handling). Raises `FieldCheckError`, naming why, if it is
    not exactly one -- the same way `self_check` reports a whole screen.
    """
    if "targets" in field:
        raise FieldCheckError(f"{name}: has multiple targets, not a single control")
    matches, expected, detail = _match_field(root, field)
    if expected != 1:
        raise FieldCheckError(f"{name}: its relation expects {expected} control(s), not one")
    if len(matches) != 1:
        raise FieldCheckError(
            f"{name}: {_classify(len(matches), 1)} ({detail}); has Candata changed?"
        )
    return matches[0]


def check_screen(root: View, config: dict, screen: str) -> list[FieldResult]:
    """`check_field` for every field of `config` that belongs to `screen`."""
    return [
        check_field(root, name, field, screen)
        for name, field in config.items()
        if name != "meta" and field.get("screen") == screen
    ]


def self_check(root: View, config: dict, screen: str) -> list[FieldResult]:
    """`check_screen`, raising `FieldCheckError` if any field did not resolve to
    exactly the expected control(s). `rpa_filler` calls this before its first
    action on `screen`; a raise here means stop, not "try anyway"."""
    results = check_screen(root, config, screen)
    failures = [r for r in results if r.status not in ("found", "skipped")]
    if failures:
        lines = "\n".join(f"  {r.field}: {r.status} ({r.detail})" for r in failures)
        raise FieldCheckError(
            f"Candata self-check failed on the {screen!r} screen; has Candata changed? "
            f"Update config/header_fields.toml:\n{lines}"
        )
    return results


# --------------------------------------------------------------------------
# Real pywinauto adapter (not exercised by the offline tests)
# --------------------------------------------------------------------------


def _safe(fn, default=None):
    try:
        value = fn()
    except Exception:
        return default
    return default if value is None else value


class PywinautoView:
    """Adapts a pywinauto UIA control to the `View` interface this module uses."""

    def __init__(self, ctrl):
        self._ctrl = ctrl

    @property
    def name(self) -> str:
        return _safe(lambda: self._ctrl.element_info.name, "") or ""

    @property
    def control_type(self) -> str:
        return _safe(lambda: self._ctrl.element_info.control_type, "") or ""

    def children(self) -> list["PywinautoView"]:
        return [PywinautoView(c) for c in _safe(self._ctrl.children, [])]

    def parent(self) -> "PywinautoView | None":
        parent = _safe(self._ctrl.parent)
        return PywinautoView(parent) if parent is not None else None

    def rectangle(self) -> tuple[int, int, int, int] | None:
        rect = _safe(self._ctrl.rectangle)
        if rect is None:
            return None
        return (rect.left, rect.top, rect.right, rect.bottom)
