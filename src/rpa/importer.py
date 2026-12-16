"""Import the invoice lines xlsx into an empty Candata CCI, checked before and after
(issue #22). The steps follow Candata's real Details Importer:

    the CCI's Lines count must read, and Import must be enabled (Candata greys it out
    once a CCI has lines) -> Import opens "Details Importer" -> Browse... opens the
    Windows "Select input file" dialog -> type the xlsx's absolute path, read it back,
    Open -> the importer's File Name must show that same path -> type Skip Rows Top
    and the default VFD / tariff treatment / country of origin, reading each back ->
    each column heading that does not already show its mapping is clicked and its
    option chosen from the menu that opens, one column at a time, then all five are
    read back -> the preview must show exactly the expected rows ->
    OK -> the CCI's Lines count must change to the expected count, and its Total
    Amount (if given) must match.

Candata shows a "Progress Information" box while it reads the file into the preview
(and while it imports); nothing is clicked or typed until that box has closed.

Every click, key and wait goes through `SafetyGuard` (src/rpa/safety.py, issue #21):
nothing here calls `time.sleep`, a real click or `type_keys` directly. `ImportActions`
is injected, like `FieldActions` in text_fields.py, so this module is testable with a
fake Candata -- no pywinauto, no Candata.

The issue's own wording says "raise an ImportError"; that name is Python's own
built-in exception, so this module raises `ImporterError` instead, the same pattern
as `FillError` (text_fields.py) and `FieldCheckError` (locate.py).

Anything unexpected -- a greyed-out Import button, a read-back mismatch, wrong column
mappings, a preview or result count that does not match, a dialog that never appears
or never closes -- is a stop for a person to look at by hand: never a retry, and
never "fix" a mismatch by deleting or re-importing rows. Every stop before OK leaves
nothing imported.
"""

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from src.rpa.keystrokes import chunk_keys, escape_for_type_keys
from src.rpa.safety import SafetyGuard

# Windows `ImportActions.window_open` is asked about.
IMPORTER = "importer"
FILE_DIALOG = "file_dialog"
PROGRESS = "progress"  # Candata's "Progress Information" box
COLUMN_MENU = "column_menu"  # the menu a preview column heading opens

# Controls, by their name in config/import_controls.toml.
IMPORT_BUTTON = "import_button"
LINES = "lines"
TOTAL_AMOUNT = "total_amount"
BROWSE_BUTTON = "browse_button"
FILE_NAME = "file_name"
SKIP_TOP_ROWS = "skip_top_rows"
OK_BUTTON = "ok_button"
CANCEL_BUTTON = "cancel_button"
FILE_DIALOG_PATH = "file_dialog_path"
FILE_DIALOG_OPEN = "file_dialog_open"


class ImporterError(RuntimeError):
    """Raised when the import cannot be safely done or verified. A stop, not a
    guess: the run ends here and a person looks at Candata by hand."""


@dataclass
class ImportActions:
    """The real UI actions this module performs, injected so the logic below is
    testable without pywinauto. Each takes a control name (the constants above,
    keys of config/import_controls.toml) or a window name (`IMPORTER`/`FILE_DIALOG`).

    `window_open` is polled while waiting for a dialog to appear or close.
    `read_text` reads an Edit's value or a Text's caption. `column_mapping` returns
    the importer preview's column headings, left to right, without the row-number
    column; `preview_rows` returns how many rows the preview shows.
    `open_column_menu(i)` clicks the heading of preview column `i` (0-based, not
    counting the row-number column), which opens `COLUMN_MENU`; `choose_column`
    clicks the option of that name in it.
    """

    window_open: Callable[[str], bool]
    is_enabled: Callable[[str], bool]
    click: Callable[[str], None]
    select_all: Callable[[str], None]
    type_keys: Callable[[str, str], None]
    read_text: Callable[[str], str]
    column_mapping: Callable[[], list[str]]
    preview_rows: Callable[[], int]
    open_column_menu: Callable[[int], None]
    choose_column: Callable[[str], None]


@dataclass(frozen=True)
class ImportSettings:
    """What to type into the importer, and the column mapping to set.

    `defaults` are (control name, value) pairs, typed in order -- e.g. the default
    VFD, tariff treatment and country of origin (config/settings.toml `[import]`).
    `column_mapping` lists Candata's option for each xlsx column, in
    config/excel_template.toml's column order.
    """

    skip_top_rows: int
    defaults: tuple[tuple[str, str], ...]
    column_mapping: tuple[str, ...]


def _count(text: str, what: str) -> int:
    text = text.strip()
    if not text.isdigit():
        raise ImporterError(f"cannot read the CCI's {what} (it shows {text!r})")
    return int(text)


def import_lines(
    guard: SafetyGuard,
    actions: ImportActions,
    xlsx: Path,
    expected_rows: int,
    settings: ImportSettings,
    *,
    expected_total: float | None = None,
    chunk_size: int = 8,
    dialog_wait_seconds: float = 10,
    import_wait_seconds: float = 60,
    check_popups: Callable[[], None] = lambda: None,
    stop_before_ok: bool = False,
    on_ok: Callable[[], None] = lambda: None,
) -> int:
    """Import `xlsx` into the CCI on screen and verify it against `expected_rows`
    (the number of `lines` in shipment.json) and, if given, `expected_total` (the
    sum of their amounts).

    With `stop_before_ok`, every step and check runs up to the preview, then Cancel
    is clicked instead of OK and the CCI's Lines count must be unchanged: a rehearsal
    that adds nothing to the entry. Returns the preview's row count then.

    `on_ok` is called just before OK is clicked: from then on Candata may hold the
    rows, even if a later check fails.

    Returns the imported row count. Raises `ImporterError` for any check that
    fails (see the module docstring), and `StopRun` (via `guard`) if Esc is pressed,
    focus is lost, a wait times out, or `check_popups` raises one for an unexpected
    window. All of these are checked before and after every action and on every
    poll of a wait, not just once at the start.
    """

    def tick() -> None:
        guard.check()
        guard.check_focus()
        check_popups()

    def wait_for(predicate: Callable[[], object], what: str, timeout: float) -> object:
        return guard.wait_until(lambda: (tick(), predicate())[-1], timeout=timeout, what=what)

    def idle() -> None:
        # While Candata's "Progress Information" box is up (reading the file into
        # the preview, or importing), the importer is locked: a click would not
        # land and keys would go to the progress box instead.
        wait_for(
            lambda: not actions.window_open(PROGRESS),
            "Candata to finish processing",
            import_wait_seconds,
        )

    def act(action: Callable[[], object]) -> object:
        # A stale state is never acted on, and the result of acting is never
        # trusted without a fresh check either.
        tick()
        idle()
        result = action()
        tick()
        return result

    def type_into(control: str, value: str) -> None:
        act(lambda: actions.click(control))
        act(lambda: actions.select_all(control))
        for chunk in chunk_keys(escape_for_type_keys(value), chunk_size):
            act(lambda chunk=chunk: actions.type_keys(control, chunk))
        shown = act(lambda: actions.read_text(control))
        if shown != value:
            raise ImporterError(f"{control} shows {shown!r} after typing {value!r}")

    tick()
    if not xlsx.is_file():
        raise ImporterError(f"{xlsx} does not exist")
    path = str(xlsx.resolve())

    lines_before = _count(act(lambda: actions.read_text(LINES)), "Lines count")
    if not act(lambda: actions.is_enabled(IMPORT_BUTTON)):
        raise ImporterError(
            "Import is greyed out: this CCI already has lines. Choose an empty CCI; "
            "never delete rows to make room"
        )
    act(lambda: actions.click(IMPORT_BUTTON))
    wait_for(lambda: actions.window_open(IMPORTER), "Details Importer", dialog_wait_seconds)

    act(lambda: actions.click(BROWSE_BUTTON))
    wait_for(lambda: actions.window_open(FILE_DIALOG), "file dialog", dialog_wait_seconds)
    type_into(FILE_DIALOG_PATH, path)
    act(lambda: actions.click(FILE_DIALOG_OPEN))
    wait_for(
        lambda: not actions.window_open(FILE_DIALOG), "file dialog to close", dialog_wait_seconds
    )
    wait_for(
        lambda: actions.read_text(FILE_NAME) == path,
        f"Details Importer to show {path}",
        dialog_wait_seconds,
    )
    # The progress box may not be up yet the moment the path shows; a filled preview
    # with no progress box is what "the file has been read" looks like.
    wait_for(
        lambda: not actions.window_open(PROGRESS) and actions.preview_rows() > 0,
        "the importer to read the file",
        import_wait_seconds,
    )

    type_into(SKIP_TOP_ROWS, str(settings.skip_top_rows))
    for control, value in settings.defaults:
        type_into(control, value)

    wanted = list(settings.column_mapping)
    mapping = act(actions.column_mapping)
    if len(mapping) != len(wanted):
        raise ImporterError(
            f"the importer shows {len(mapping)} column(s) {mapping}, expected {len(wanted)} "
            f"for {wanted}: is this the right file? Nothing was imported: click Cancel"
        )
    for column, option in enumerate(wanted):
        if mapping[column] == option:
            continue
        act(lambda column=column: actions.open_column_menu(column))
        wait_for(
            lambda: actions.window_open(COLUMN_MENU),
            f"the menu of column {column + 1}",
            dialog_wait_seconds,
        )
        act(lambda option=option: actions.choose_column(option))
        wait_for(
            lambda: not actions.window_open(COLUMN_MENU),
            f"the menu of column {column + 1} to close",
            dialog_wait_seconds,
        )
    mapping = act(actions.column_mapping)
    if mapping != wanted:
        raise ImporterError(
            f"the importer's columns are {mapping} after setting them, not {wanted}. "
            "Nothing was imported: click Cancel"
        )

    # `wait_until` only accepts a truthy result: wrap counts in a 1-tuple so a
    # genuine 0 is not mistaken for "not ready yet".
    (preview,) = wait_for(
        lambda: (
            None
            if actions.window_open(PROGRESS)
            else ((n,) if (n := actions.preview_rows()) else None)
        ),
        "the importer's preview",
        dialog_wait_seconds,
    )
    if preview != expected_rows:
        raise ImporterError(
            f"the importer's preview shows {preview} row(s), expected {expected_rows}. "
            "Nothing was imported: check Skip Rows and the file, then click Cancel"
        )

    if stop_before_ok:
        act(lambda: actions.click(CANCEL_BUTTON))
        wait_for(
            lambda: not actions.window_open(IMPORTER),
            "Details Importer to close",
            dialog_wait_seconds,
        )
        lines_after = _count(act(lambda: actions.read_text(LINES)), "Lines count")
        if lines_after != lines_before:
            raise ImporterError(
                f"the CCI's Lines count changed from {lines_before} to {lines_after} "
                "although Cancel was clicked; check Candata by hand"
            )
        return preview

    on_ok()
    act(lambda: actions.click(OK_BUTTON))
    wait_for(
        lambda: not actions.window_open(IMPORTER),
        "Details Importer to close",
        import_wait_seconds,
    )

    def lines_changed() -> tuple[int] | None:
        if actions.window_open(PROGRESS):
            return None
        text = actions.read_text(LINES).strip()
        if not text.isdigit() or int(text) == lines_before:
            return None
        return (int(text),)

    (imported,) = wait_for(lines_changed, "the CCI's Lines count to change", import_wait_seconds)
    tick()  # a stop signal set exactly as the count became ready must still win
    if imported != expected_rows:
        raise ImporterError(
            f"imported {imported} row(s), expected {expected_rows}; check Candata by hand, "
            "do not delete or re-import rows"
        )
    if expected_total is not None:
        shown = act(lambda: actions.read_text(TOTAL_AMOUNT)).strip()
        try:
            total = float(shown.replace(",", ""))
        except ValueError:
            raise ImporterError(
                f"cannot read the CCI's Total Amount (it shows {shown!r})"
            ) from None
        if abs(total - expected_total) > 0.005:
            raise ImporterError(
                f"Candata's Total Amount is {total:.2f}, expected {expected_total:.2f}; "
                "check Candata by hand, do not delete or re-import rows"
            )
    return imported
