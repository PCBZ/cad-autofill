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

Nothing here imports pywinauto: the UI actions come in through `Steps`
(src/rpa/windows.py builds the real ones), so the tests drive it with fakes.
"""

import datetime as dt
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import ValidationError

from src.rpa import autocomplete_fields, text_fields
from src.rpa.autocomplete_fields import AUTOCOMPLETE_FIELD_TYPE, AutocompleteActions
from src.rpa.importer import ImporterError
from src.rpa.locate import FieldCheckError, View, self_check
from src.rpa.safety import PreRunNotConfirmed, SafetyGuard, StopRun, confirm_before_run
from src.rpa.text_fields import TEXT_FIELD_TYPES, FieldActions
from src.schema import Scalar, Shipment

SHIPMENT_FILE = "shipment.json"
# The same as src.excel_writer.FILE_NAME (a test checks): excel_writer needs
# requirements-extract.txt, which the Candata (fill-only) computer does not install.
XLSX_FILE = "invoice_lines.xlsx"
FILL_LOG = "fill_log.md"

# How a field is filled.
TEXT = "text"
AUTOCOMPLETE = "autocomplete"
MANUAL = "manual"  # no filler yet: the person types it

# What happened to a field (FillResult.fields).
FILLED = "filled"
EMPTY = "skipped"  # what the fillers return for an empty value
TYPE_BY_HAND = "manual"
FAILED = "failed"
NOT_REACHED = "not reached"

# The stages, in order: (name, the screen the person opens for it). The first two
# names are the `screen` values of config/header_fields.toml.
IMPORT = "import"
STAGES = (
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
)


class FillInputError(RuntimeError):
    """extract's output is missing, not finished or out of date. Nothing was touched."""


class FillSettingsError(RuntimeError):
    """The field or import config does not allow this run yet. Nothing was touched."""


@dataclass(frozen=True)
class PlannedField:
    name: str
    screen: str  # "header" or "cci"
    how: str  # TEXT, AUTOCOMPLETE or MANUAL
    value: Scalar | None  # None: nothing extracted


@dataclass
class Steps:
    """What touches Candata, injected (src/rpa/windows.py `connect` builds the real
    ones). `bring_to_front` waits for the person to click Candata and returns its main
    window; `import_lines(xlsx, expected_rows, expected_total)` runs the import and
    returns the imported row count."""

    say: Callable[[str], None]
    confirm: Callable[[str], str]
    bring_to_front: Callable[[], View]
    text_actions: Callable[[str], FieldActions]
    autocomplete_actions: Callable[[str], AutocompleteActions]
    import_lines: Callable[[Path, int, float | None], int]
    wait_seconds: float = 10


@dataclass
class FillResult:
    fields: dict[str, str] = field(default_factory=dict)  # field name -> FILLED, EMPTY, ...
    imported: int | None = None  # rows imported, once the import has passed its checks
    stopped: str | None = None  # why the run stopped early; None if it reached the end


# -- before touching anything --------------------------------------------------------


def load_shipment(output_dir: Path) -> Shipment:
    """The shipment extract finished, with its xlsx. Raises `FillInputError` if
    shipment.json is missing or invalid, its validation is not passed, it has no
    invoice lines, or invoice_lines.xlsx is missing or older than shipment.json."""
    path = output_dir / SHIPMENT_FILE
    xlsx = output_dir / XLSX_FILE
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
    if not xlsx.is_file():
        raise FillInputError(f"{xlsx} does not exist: run extract again")
    if xlsx.stat().st_mtime < path.stat().st_mtime:
        raise FillInputError(
            f"{xlsx} is older than {SHIPMENT_FILE}: run extract again so they match"
        )
    return shipment


def plan_fields(shipment: Shipment, config: dict) -> list[PlannedField]:
    """Every field config/header_fields.toml puts on a screen (deferred fields left
    out), in its order, with how it is filled and the shipment's value for it."""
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
        plan.append(PlannedField(name, spec.get("screen", ""), how, value))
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
    unknown = sorted({f.screen for f in plan} - {name for name, _ in STAGES})
    if unknown:
        raise FillSettingsError(f"config/header_fields.toml: unknown screen(s) {unknown}")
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
    guard: SafetyGuard,
    steps: Steps,
) -> FillResult:
    """Run the stages in order and return what happened. Never raises for a stop
    (see STOPS) or an unexpected error: the run ends there and `FillResult.stopped`
    says why, so the log is always written. Call `check_ready` first."""
    plan = plan_fields(shipment, field_config)
    result = FillResult(
        fields={f.name: TYPE_BY_HAND if f.how == MANUAL else NOT_REACHED for f in plan}
    )
    stage = current = ""
    try:
        for stage, where in STAGES:
            current = ""
            steps.say(f"\nNext: open {where} in Candata.")
            confirm_before_run(confirm=steps.confirm, warn=steps.say)
            root = steps.bring_to_front()
            guard.check()  # Esc pressed while the person was switching screens
            if stage == IMPORT:
                total = round(sum(line.amount for line in shipment.lines), 2)
                result.imported = steps.import_lines(xlsx, len(shipment.lines), total)
                continue
            self_check(root, field_config, stage)
            for planned in plan:
                if planned.screen != stage or planned.how == MANUAL:
                    continue
                current = planned.name
                result.fields[current] = _fill_one(planned, field_config, root, guard, steps)
            current = ""
    except STOPS as e:
        result.stopped = f"{stage}: {e}"
    except Exception as e:  # noqa: BLE001 - anything unexpected is a stop too; the log must be written
        result.stopped = f"{stage}: unexpected error {type(e).__name__}: {e}"
    if result.stopped and current:
        result.fields[current] = FAILED
    return result


def _fill_one(
    planned: PlannedField, config: dict, root: View, guard: SafetyGuard, steps: Steps
) -> str:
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
    )


# -- the log -------------------------------------------------------------------------

FIELD_RESULTS = {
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
    else:
        imported = f"Not imported ({lines_count} lines in {XLSX_FILE})."
    if result.stopped:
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
    if result.stopped:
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
