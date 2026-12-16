"""`main.py fill` (issue #28): fill one shipment into Candata from extract's output,
import its invoice lines, and stop before submission.

    load and check output/<shipment>/ (nothing touched yet)
    -> header screen: self-check, text fields, drop-down fields
    -> CCI: self-check, text fields, drop-down fields
    -> CCI Details tab: import invoice_lines.xlsx
    -> fill_log.md: what was filled, what to type by hand, where it stopped

A person opens each screen. Before each stage fill says which screen it needs and
waits for a typed "go" (with the warning not to touch the mouse or keyboard); then
the person clicks Candata and the stage starts. fill never navigates, saves or
submits, and it never clicks a CCI's Add.

Only fields with a filler are typed: text, integer and decimal fields
(src/rpa/text_fields.py) and drop-down fields (src/rpa/autocomplete_fields.py). The
rest (shipper, consignee, vendor, purchaser, eta, vessel_voyage) are listed in the log
with their value, for the person to type. Any stop -- a field that cannot be filled or
read back, a failed self-check or import check, Esc, Candata losing focus, an
unexpected window -- ends the run there: the rest is not attempted, and the log says
what is on screen.

Each stage checks focus and Candata's windows before every click, select-all and
typed chunk: a window that was not open when the person typed "go" stops the run with
a screenshot. The log is written before the first stage and again after every field
and stage, so a run that was interrupted reads as unfinished, not as an older run.

Nothing here imports pywinauto: the UI actions come in through `Steps`
(src/rpa/windows.py builds the real ones), so the tests drive it with fakes.
"""

import datetime as dt
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, ValidationError

from src import handoff
from src.rpa import autocomplete_fields, text_fields
from src.rpa.autocomplete_fields import AUTOCOMPLETE_FIELD_TYPE, AutocompleteActions
from src.rpa.importer import ImporterError
from src.rpa.locate import FieldCheckError, View, self_check
from src.rpa.safety import PreRunNotConfirmed, SafetyGuard, StopRun, confirm_before_run
from src.rpa.text_fields import TEXT_FIELD_TYPES, FieldActions
from src.schema import Scalar, Shipment

SHIPMENT_FILE = handoff.SHIPMENT_FILE
XLSX_FILE = handoff.XLSX_FILE
FILL_LOG = "fill_log.md"

# A config/header_fields.toml `screen`, and a stage of the run (the screens, then the
# import on the CCI's Details tab).
Screen = Literal["header", "cci"]
Stage = Screen | Literal["import"]
# How a field is filled: by a filler, or by the person (no filler yet).
FillMethod = Literal["text", "autocomplete", "manual"]
# What happened to a field. "skipped" is what the fillers return for an empty value.
FieldOutcome = Literal["filled", "skipped", "manual", "failed", "not reached"]

TEXT: FillMethod = "text"
AUTOCOMPLETE: FillMethod = "autocomplete"
MANUAL: FillMethod = "manual"

FILLED: FieldOutcome = "filled"
EMPTY: FieldOutcome = "skipped"
TYPE_BY_HAND: FieldOutcome = "manual"
FAILED: FieldOutcome = "failed"
NOT_REACHED: FieldOutcome = "not reached"

# The stages, in order: (stage, the screen the person opens for it).
IMPORT: Stage = "import"
STAGES: tuple[tuple[Stage, str], ...] = (
    ("header", "the new entry's shipment header screen"),
    ("cci", "the entry's CCI, on its Invoice Details"),
    (IMPORT, "the same CCI's Details tab, with no lines yet (Import must be enabled)"),
)

# Every stop a stage can raise. The two FillErrors are separate classes.
STOPS = (
    text_fields.FillError,
    autocomplete_fields.FillError,
    FieldCheckError,
    ImporterError,
    StopRun,
    PreRunNotConfirmed,
    handoff.HandoffError,
)


class FillInputError(RuntimeError):
    """extract's output is missing, not finished or out of date. Nothing was touched."""


class FillSettingsError(RuntimeError):
    """The field or import config does not allow this run yet. Nothing was touched."""


class PlannedField(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    screen: Screen
    how: FillMethod
    value: Scalar | None  # None: nothing extracted


class FillResult(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_assignment=True)

    fields: dict[str, FieldOutcome] = {}
    imported: int | None = None  # rows imported, once the import has passed its checks
    # Import OK was about to be clicked: Candata may hold the rows even if a check
    # after it failed.
    import_attempted: bool = False
    stopped: str | None = None  # why the run stopped early; None if it reached the end
    finished: bool = False  # False while running, and in the log of an interrupted run


@dataclass
class Steps:
    """What touches Candata, injected (src/rpa/windows.py `connect` builds the real
    ones). `bring_to_front` waits for the person to click Candata and returns its main
    window. `popup_check(stage)` takes the windows open now as that stage's baseline
    and returns the check to run before every action. `import_lines(xlsx,
    expected_rows, expected_total, on_ok)` runs the import, calls `on_ok` just before
    it clicks Import OK, and returns the imported row count."""

    say: Callable[[str], None]
    confirm: Callable[[str], str]
    bring_to_front: Callable[[], View]
    popup_check: Callable[[Stage], Callable[[], None]]
    text_actions: Callable[[str], FieldActions]
    autocomplete_actions: Callable[[str], AutocompleteActions]
    import_lines: Callable[[Path, int, float | None, Callable[[], None]], int]
    wait_seconds: float = 10


# -- before touching anything --------------------------------------------------------


def load_shipment(output_dir: Path) -> tuple[Shipment, str]:
    """The shipment extract finished, and the SHA-256 of its xlsx. Raises
    `FillInputError` if shipment.json is missing or invalid, its validation is not
    passed, it has no invoice lines, or it and invoice_lines.xlsx do not match the
    fill_manifest.json extract wrote with them (src/handoff.py)."""
    path = output_dir / SHIPMENT_FILE
    if not path.is_file():
        raise FillInputError(f"{path} does not exist: run `python main.py extract` first")
    try:
        shipment = Shipment.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValidationError) as e:
        raise FillInputError(f"cannot read {path}: {e}") from e
    if shipment.validation is None or not shipment.validation.passed:
        raise FillInputError(
            f"{path} has open validation issues: finish the review (validation_report.md), "
            "then run extract again"
        )
    if not shipment.lines:
        raise FillInputError(f"{path} has no invoice lines to import")
    try:
        hashes = handoff.check_manifest(output_dir)
    except (OSError, handoff.HandoffError) as e:
        raise FillInputError(str(e)) from e
    return shipment, hashes[XLSX_FILE]


def plan_fields(shipment: Shipment, config: dict) -> list[PlannedField]:
    """Every field config/header_fields.toml puts on a screen (deferred fields left
    out), in its order, with how it is filled and the shipment's value for it. Raises
    `FillSettingsError` for a field whose `screen` is not one fill knows."""
    plan = []
    for name, spec in config.items():
        if name == "meta" or spec.get("strategy") == "deferred":
            continue
        kind = spec.get("type")
        if kind in TEXT_FIELD_TYPES:
            how = TEXT
        elif kind == AUTOCOMPLETE_FIELD_TYPE:
            how = AUTOCOMPLETE
        else:
            how = MANUAL
        found = getattr(shipment.header, name, None)
        value = None if found is None or found.value == "" else found.value
        try:
            plan.append(PlannedField(name=name, screen=spec.get("screen"), how=how, value=value))
        except ValidationError:
            raise FillSettingsError(
                f"config/header_fields.toml: {name} has screen {spec.get('screen')!r}, "
                "not 'header' or 'cci'"
            ) from None
    return plan


def check_ready(field_config: dict, import_config: dict, plan: list[PlannedField]) -> None:
    """Refuse the run before anything is touched, rather than stop halfway: raises
    `FillSettingsError` unless config/header_fields.toml `[meta] automation_enabled`
    is true, every field fill would type is `status = "verified"`, and
    config/import_controls.toml is `status = "confirmed"`. A person sets these after
    the dry runs (issues #23, #24, #22); this code never does."""
    if not field_config.get("meta", {}).get("automation_enabled"):
        raise FillSettingsError(
            "config/header_fields.toml: [meta] automation_enabled is not true. A person "
            "turns it on after the text and drop-down dry runs (issues #23, #24) pass"
        )
    not_verified = sorted(
        f.name
        for f in plan
        if f.how != MANUAL
        and f.value is not None
        and field_config[f.name].get("status") != "verified"
    )
    if not_verified:
        raise FillSettingsError(
            f"config/header_fields.toml: not status = 'verified' yet: {', '.join(not_verified)}"
        )
    status = import_config.get("meta", {}).get("status")
    if status != "confirmed":
        raise FillSettingsError(
            f"config/import_controls.toml: [meta] status is {status!r}, not 'confirmed'"
        )


# -- the run --------------------------------------------------------------------------


def run_fill(
    shipment: Shipment,
    field_config: dict,
    xlsx: Path,
    xlsx_sha256: str,
    guard: SafetyGuard,
    steps: Steps,
    *,
    progress: Callable[[FillResult], None] = lambda result: None,
) -> FillResult:
    """Run the stages in order and return what happened. Never raises for a stop
    (see STOPS) or an unexpected error: the run ends there and `FillResult.stopped`
    says why, so the log is always written. `progress` gets the result so far before
    the first stage and after every field and stage (to rewrite the log); if it
    raises, that is a stop too. The xlsx is checked against `xlsx_sha256` (from
    `load_shipment`) again just before the import. Call `check_ready` first."""
    plan = plan_fields(shipment, field_config)
    result = FillResult(
        fields={f.name: TYPE_BY_HAND if f.how == MANUAL else NOT_REACHED for f in plan}
    )
    stage: Stage | str = ""
    current = ""
    try:
        progress(result)
        for stage, where in STAGES:
            current = ""
            steps.say(f"\nNext: open {where} in Candata.")
            confirm_before_run(confirm=steps.confirm, warn=steps.say)
            root = steps.bring_to_front()
            guard.check()  # Esc pressed while the person was switching screens
            check_popups = steps.popup_check(stage)
            check_popups()
            if stage == IMPORT:
                if handoff.sha256(xlsx) != xlsx_sha256:
                    raise handoff.HandoffError(
                        f"{xlsx} changed since fill started; nothing was imported"
                    )
                total = round(sum(line.amount for line in shipment.lines), 2)
                result.imported = steps.import_lines(
                    xlsx, len(shipment.lines), total, lambda: _attempted(result)
                )
                progress(result)
                continue
            self_check(root, field_config, stage)
            for planned in plan:
                if planned.screen != stage or planned.how == MANUAL:
                    continue
                current = planned.name
                if planned.value is None:
                    # Nothing to type: not touched, so its config status does not matter.
                    result.fields[current] = EMPTY
                else:
                    result.fields[current] = _fill_one(
                        planned, field_config, root, guard, steps, check_popups
                    )
                current = ""
                progress(result)
    except STOPS as e:
        result.stopped = f"{stage}: {e}"
    except Exception as e:  # noqa: BLE001 - anything unexpected is a stop too; the log must be written
        result.stopped = f"{stage}: unexpected error {type(e).__name__}: {e}"
    if result.stopped and current:
        result.fields[current] = FAILED
    result.finished = True
    return result


def _attempted(result: FillResult) -> None:
    result.import_attempted = True


def _fill_one(
    planned: PlannedField,
    config: dict,
    root: View,
    guard: SafetyGuard,
    steps: Steps,
    check_popups: Callable[[], None],
) -> FieldOutcome:
    spec = config[planned.name]
    if planned.how == TEXT:
        return text_fields.fill_text_field(
            planned.name,
            spec,
            planned.value,
            root,
            guard,
            steps.text_actions(planned.name),
            wait_seconds=steps.wait_seconds,
            check_popups=check_popups,
        )
    return autocomplete_fields.fill_autocomplete_field(
        planned.name,
        spec,
        planned.value,
        root,
        guard,
        steps.autocomplete_actions(planned.name),
        candidate_wait_seconds=steps.wait_seconds,
        wait_seconds=steps.wait_seconds,
        check_popups=check_popups,
    )


# -- the log -------------------------------------------------------------------------

FIELD_RESULTS: dict[FieldOutcome, str] = {
    FILLED: "filled, read back",
    EMPTY: "nothing extracted: left blank",
    FAILED: "**stopped here**: check this box",
    NOT_REACHED: "not reached",
}


def _cell(value: object) -> str:
    return " ".join(str(value).split()).replace("|", "\\|")


def fill_log(
    shipment_name: str,
    shipment: Shipment,
    plan: list[PlannedField],
    result: FillResult,
    now: dt.datetime,
) -> str:
    """fill_log.md: one row per field, the import, and what the person does next.
    Holds the values to type by hand, so it stays in output/ like shipment.json."""
    rows = []
    for f in plan:
        status = result.fields.get(f.name, NOT_REACHED)
        if status == TYPE_BY_HAND and f.value is None:
            text = "type by hand (nothing extracted)"
        elif status == TYPE_BY_HAND:
            text = f"type by hand: `{_cell(f.value)}`"
        else:
            text = FIELD_RESULTS.get(status, status)
        rows.append(f"| {f.name} | {f.screen} | {text} |")
    lines_count = len(shipment.lines)
    if result.imported is not None:
        imported = (
            f"Imported {result.imported} of {lines_count} lines; Lines and Total Amount match."
        )
    elif result.import_attempted:
        imported = (
            "**Import OK was clicked, but the result was not verified.** Check the CCI's "
            f"lines and Total Amount by hand ({lines_count} lines expected). Do not import "
            "again and do not delete rows."
        )
    else:
        imported = f"Not imported ({lines_count} lines in {XLSX_FILE})."
    if not result.finished:
        outcome = (
            "**Not finished: fill is still running, or was interrupted.** Look at Candata "
            "before doing anything; the rows below show how far it got."
        )
    elif result.stopped:
        outcome = f"Stopped early: {_cell(result.stopped)}"
    else:
        outcome = "Reached the end and stopped before submission."
    out = [
        f"# Fill log: {shipment_name}",
        "",
        f"Run {now:%Y-%m-%d %H:%M}. {outcome}",
        "",
        "Candata was not saved and not submitted.",
        "",
        "## Header fields",
        "",
        "| Field | Screen | Result |",
        "| --- | --- | --- |",
        *rows,
        "",
        "## Invoice lines",
        "",
        imported,
        "",
        "## Next",
        "",
    ]
    if result.stopped or not result.finished:
        out.append(
            "1. Look at what is on screen. Finish the entry by hand, or close it without "
            "saving and run fill again on a new entry."
        )
    else:
        out.append('1. Type the fields marked "type by hand".')
    out += [
        "2. Check the entry against the documents and validation_report.md.",
        "3. Save and submit it yourself.",
        "",
    ]
    return "\n".join(out)


def write_fill_log(output_dir: Path, text: str) -> Path:
    path = output_dir / FILL_LOG
    path.write_text(text, encoding="utf-8")
    return path
