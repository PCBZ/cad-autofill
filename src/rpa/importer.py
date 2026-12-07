"""Import the invoice lines xlsx into a Candata entry, with a row-count check
(issue #22).

    click the import button -> file dialog -> type the xlsx's absolute path, read it
    back -> press Open -> wait for the dialog to close -> wait for the import to
    finish -> compare the imported row count with shipment.json's line count

Every click, key and wait goes through `SafetyGuard` (src/rpa/safety.py, issue
#21): nothing here calls `time.sleep`, a real click or `type_keys` directly.
`ImportActions` is injected, like `FieldActions` in text_fields.py, so this
module is testable with a fake import dialog -- no pywinauto, no Candata.

The issue's own wording says "raise an ImportError"; that name is Python's own
built-in exception, so this module raises `ImporterError` instead, the same
pattern as `FillError` (text_fields.py) and `FieldCheckError` (locate.py).

A row-count mismatch, a read-back mismatch, a dialog that never appears or
never closes, or an import that never finishes are all a stop for a person to
look at by hand -- never a retry, and never "fix" the mismatch by deleting or
re-importing rows.
"""

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from src.rpa.keystrokes import chunk_keys, escape_for_type_keys
from src.rpa.safety import SafetyGuard


class ImporterError(RuntimeError):
    """Raised when the import cannot be safely done or verified. A stop, not a
    guess: the run ends here and a person looks at Candata by hand."""


@dataclass
class ImportActions:
    """The real UI actions this module performs, injected so the logic below is
    testable without pywinauto. Unlike `FieldActions` in text_fields.py, each of
    these targets one fixed Candata (or file dialog) control -- there is no
    field name to resolve, since the import button, the file dialog's own
    controls and the result display are each a single, specific control.

    `click_import_button`/`click_path_box`/`select_all_path`/`type_keys`/
    `click_open` return nothing. `dialog_is_open` is read on every poll while
    waiting for the file dialog to appear, and again (negated) while waiting
    for it to close. `read_path` reads the file dialog's file name box.
    `read_row_count` returns `None` while the import has not finished yet (the
    result is not shown, or is still updating), and the row count once it is
    done -- like `FieldActions.read_value`, read as "" meaning "not ready yet"
    in text_fields.py.
    """

    click_import_button: Callable[[], None]
    dialog_is_open: Callable[[], bool]
    click_path_box: Callable[[], None]
    select_all_path: Callable[[], None]
    type_keys: Callable[[str], None]
    read_path: Callable[[], str]
    click_open: Callable[[], None]
    read_row_count: Callable[[], int | None]


def import_lines(
    guard: SafetyGuard,
    actions: ImportActions,
    xlsx: Path,
    expected_rows: int,
    *,
    chunk_size: int = 8,
    dialog_wait_seconds: float = 10,
    import_wait_seconds: float = 60,
    check_popups: Callable[[], None] = lambda: None,
) -> int:
    """Import `xlsx` into Candata and verify the row count against
    `expected_rows` (the number of `lines` in shipment.json).

    Returns the imported row count on success. Raises `ImporterError` if
    `xlsx` does not exist, the file dialog never appears or never closes, the
    path read back does not match what was typed, the import does not finish
    within `import_wait_seconds`, or the imported row count does not match
    `expected_rows`. Raises `StopRun` (via `guard`) if Esc is pressed, focus is
    lost, or `check_popups` (if given -- a no-op by default, since this module
    has no pywinauto of its own to enumerate windows with) raises one itself,
    for an unexpected window appearing mid-import. All of these are checked
    before every click and on every poll of a wait, not just once at the
    start: the file dialog and import waits can run up to a minute, long
    enough for focus to move or a popup to appear partway through.
    """

    def tick() -> None:
        guard.check()
        guard.check_focus()
        check_popups()

    # `tick()` runs immediately before *and* after every action and read below,
    # not just between two adjacent ones: a stale state is never acted on, and
    # the result of acting is never trusted without a fresh check either.
    tick()
    if not xlsx.is_file():
        raise ImporterError(f"{xlsx} does not exist")
    path = str(xlsx.resolve())

    tick()
    actions.click_import_button()
    tick()
    guard.wait_until(
        lambda: (tick(), actions.dialog_is_open())[-1],
        timeout=dialog_wait_seconds,
        what="import file dialog",
    )

    escaped = escape_for_type_keys(path)
    tick()
    actions.click_path_box()
    tick()
    actions.select_all_path()
    tick()
    for chunk in chunk_keys(escaped, chunk_size):
        actions.type_keys(chunk)
        tick()

    read_back = actions.read_path()
    tick()
    if read_back != path:
        raise ImporterError(f"file dialog shows {read_back!r} after typing {path!r}")

    tick()
    actions.click_open()
    tick()
    guard.wait_until(
        lambda: (tick(), not actions.dialog_is_open())[-1],
        timeout=dialog_wait_seconds,
        what="import file dialog to close",
    )

    def poll_row_count() -> tuple[int] | None:
        tick()
        value = actions.read_row_count()
        # `wait_until` only accepts a truthy result, so a genuine 0 (Candata
        # imported nothing) must not look like "not ready yet" the way `None`
        # does: wrap it in a 1-tuple, always truthy even for (0,).
        return None if value is None else (value,)

    (imported,) = guard.wait_until(
        poll_row_count, timeout=import_wait_seconds, what="import to finish"
    )
    tick()  # a stop signal set exactly as the count became ready must still win
    if imported != expected_rows:
        raise ImporterError(
            f"imported {imported} row(s), expected {expected_rows}; check Candata by hand, "
            "do not delete or re-import rows"
        )
    return imported
