"""The real Windows side of the RPA modules: pywinauto actions for text_fields,
autocomplete_fields and importer, the popup rules for an import, and `connect`, which
`main.py fill` (issue #28) uses to drive Candata.

Moved here from tools/demo_text_fields.py, tools/demo_autocomplete_fields.py,
tools/demo_import.py and tools/dry_run_common.py, so `main.py fill` and the dry-run
tools share one copy; the tools import it from here. Listing top-level windows stays
in tools/scan_candata_controls.py, which every tool already uses for it.

Importing this module needs neither pywinauto nor Windows: pywinauto and ctypes are
imported inside the functions that use them. Only the pure parts (the popup rules,
`import_settings`, `wait_for_focus`) have offline tests; the rest is checked by the
dry runs on the Candata computer.
"""

import time
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

from src.fill import Steps
from src.rpa.autocomplete_fields import AutocompleteActions
from src.rpa.importer import (
    COLUMN_MENU,
    FILE_DIALOG,
    IMPORTER,
    PROGRESS,
    ImportActions,
    ImporterError,
    ImportSettings,
    import_lines,
)
from src.rpa.locate import ConfigError, FieldCheckError, PywinautoView, resolve_control, walk
from src.rpa.safety import SafetyGuard, WindowId
from src.rpa.text_fields import FieldActions
from tools.scan_candata_controls import enumerate_windows, pick_target

IMPORT_DEFAULT_FIELDS = ("default_vfd", "default_tariff_treatment", "default_country_of_origin")
# Windows' own hover tooltips, the file dialog's File name autocomplete list (which
# opens while a path is typed), and the drop shadow Windows draws under such a list
# (an unowned window that takes no input): never a dialog to answer.
NOT_POPUP_CLASSES = {"tooltips_class32", "Auto-Suggest Dropdown", "SysShadow"}
DIALOG_CLASS = "#32770"  # every Windows message box and dialog box
# A Windows popup menu: what a preview column heading in Details Importer opens.
MENU_CLASS = "#32768"
GW_OWNER = 4
CANDATA_PROCESS = "candata"  # exe name regex, the dry-run tools' --process default


class CandataNotFound(RuntimeError):
    """No usable Candata window: not running, or minimized."""


# -- focus ---------------------------------------------------------------------


def wait_for_focus(
    guard: SafetyGuard,
    target_pid: int,
    timeout: float = 10,
    *,
    say: Callable[[str], None] = print,
    clock: Callable[[], float] = time.perf_counter,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Poll for Candata to come to the front: the console running the command has
    focus when it starts, not Candata. Checks the stop signal every poll (same as
    SafetyGuard.wait_until), so Esc aborts this wait immediately instead of only once
    it ends. Returns either way once `timeout` is up: the caller's `check_focus` then
    stops the run if Candata is still not in front."""
    guard.check()
    if guard._get_foreground_pid() == target_pid:
        return
    say(f"Click the Candata window to bring it to the front (waiting up to {timeout:g}s)...")
    deadline = clock() + timeout
    while clock() < deadline and guard._get_foreground_pid() != target_pid:
        guard.check()
        sleep(0.2)
    guard.check()


# -- header fields ---------------------------------------------------------------


def _read_value(view: PywinautoView) -> str:
    try:
        return str(view._ctrl.get_value())
    except Exception:
        return view._ctrl.window_text()


def text_field_actions() -> FieldActions:
    """pywinauto actions for src.rpa.text_fields."""

    def click_input(view: PywinautoView) -> None:
        view._ctrl.click_input()

    def select_all(view: PywinautoView) -> None:
        view._ctrl.type_keys("^a")

    def type_keys(view: PywinautoView, chunk: str) -> None:
        view._ctrl.type_keys(chunk, with_spaces=True)

    return FieldActions(
        click_input=click_input, select_all=select_all, type_keys=type_keys, read_value=_read_value
    )


def find_candidate_list(backend: str, target_pid: int, near: PywinautoView) -> list[PywinautoView]:
    """Best-effort, unverified (issue #24): a UIA List control near `near` (the typed
    field), else one found by scanning the process's other top-level windows. Returns
    its ListItem children, or []. How Candata shows its candidate list has not been
    seen on the real machine yet; expect to revise this after the #24 dry run."""
    import pywinauto

    for ctrl in walk(near.parent() or near):
        if ctrl.control_type == "List":
            return [c for c in ctrl.children() if c.control_type == "ListItem"]

    for w in enumerate_windows():
        if w.pid != target_pid or w.minimized:
            continue
        try:
            candidate_window = PywinautoView(
                pywinauto.Desktop(backend=backend).window(handle=w.hwnd).wrapper_object()
            )
        except Exception:
            continue
        if candidate_window.control_type == "List":
            return [c for c in candidate_window.children() if c.control_type == "ListItem"]
        for ctrl in walk(candidate_window):
            if ctrl.control_type == "List":
                return [c for c in ctrl.children() if c.control_type == "ListItem"]
    return []


def autocomplete_actions(backend: str, target_pid: int) -> AutocompleteActions:
    """pywinauto actions for src.rpa.autocomplete_fields."""
    text = text_field_actions()

    def list_candidates(view: PywinautoView) -> list[PywinautoView]:
        return find_candidate_list(backend, target_pid, view)

    def select_candidate(candidate: PywinautoView) -> None:
        candidate._ctrl.click_input()

    return AutocompleteActions(
        click_input=text.click_input,
        select_all=text.select_all,
        type_keys=text.type_keys,
        read_value=text.read_value,
        list_candidates=list_candidates,
        select_candidate=select_candidate,
    )


# -- the import ------------------------------------------------------------------


def window_facts(hwnd: int) -> tuple[bool, str, int]:
    """(visible, class name, owner hwnd) of a top-level window."""
    import ctypes

    user32 = ctypes.windll.user32
    cls = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, cls, 256)
    return bool(user32.IsWindowVisible(hwnd)), cls.value, user32.GetWindow(hwnd, GW_OWNER) or 0


def is_visible(hwnd: int) -> bool:
    return window_facts(hwnd)[0]


def describe(hwnd: int) -> str:
    visible, cls, owner = window_facts(hwnd)
    return f"hwnd={hwnd:#x} class={cls!r} visible={visible} owner={owner:#x}"


class PopupPolicy:
    """Which of Candata's visible top-level windows may be open during an import.

    Allowed: a window already open when the run started (matched by hwnd, issue
    #73); a tooltip, autocomplete list or drop shadow; a popup menu while Details
    Importer is open (a column heading's menu); a non-dialog helper window the file
    dialog owns (the autocomplete list opens several while a path is typed); and a
    window with an allowed title while it is the only one with that title. The
    importer and the file dialog open once per run, so for those `single_use_titles`
    only the first hwnd seen is allowed: a later, different window reusing the title
    is not let through. Anything else -- a Candata error box, the file dialog's own
    "file not found" message box -- is unexpected.

    Hidden windows are left out by the caller's window list, not trusted: one that
    becomes visible later is judged then, even if it existed at the start.

    A stage without the import dialogs passes None for their titles.
    """

    def __init__(
        self,
        baseline_hwnds: set[int],
        allowed_titles: set[str],
        *,
        importer_title: str | None,
        file_dialog_title: str | None,
        single_use_titles: set[str],
        facts=window_facts,
    ):
        self.baseline_hwnds = baseline_hwnds
        self.allowed_titles = allowed_titles
        self.importer_title = importer_title
        self.file_dialog_title = file_dialog_title
        self.single_use_titles = single_use_titles
        self._facts = facts
        self._first_hwnd: dict[str, int] = {}

    def unexpected(self, current: list[WindowId]) -> list[WindowId]:
        title_counts = Counter(w.title for w in current)
        file_dialog = [
            w.hwnd
            for w in current
            if self.file_dialog_title is not None and w.title == self.file_dialog_title
        ]
        file_dialog_hwnd = file_dialog[0] if len(file_dialog) == 1 else None
        importer_open = self.importer_title is not None and title_counts[self.importer_title] > 0
        return [
            w
            for w in current
            if not self._allowed(w, title_counts, file_dialog_hwnd, importer_open)
        ]

    def _allowed(self, window, title_counts, file_dialog_hwnd, importer_open) -> bool:
        if window.hwnd in self.baseline_hwnds:
            return True
        visible, cls, owner = self._facts(window.hwnd)
        if not visible or cls in NOT_POPUP_CLASSES:
            return True  # hidden since it was listed: judged again once shown
        if importer_open and cls == MENU_CLASS:
            return True
        if file_dialog_hwnd is not None and owner == file_dialog_hwnd and cls != DIALOG_CLASS:
            return True
        if window.title not in self.allowed_titles or title_counts[window.title] != 1:
            return False
        if window.title in self.single_use_titles:
            return self._first_hwnd.setdefault(window.title, window.hwnd) == window.hwnd
        return True


class CandataUI:
    """Candata's main window and its two import dialogs, with each control resolved
    through config/import_controls.toml and cached per window handle (a dialog that
    is closed and reopened gets a new handle, so nothing stale is reused)."""

    def __init__(self, pywinauto, config: dict, main_root: PywinautoView, pid: int, backend: str):
        self._desktop = pywinauto.Desktop(backend=backend)
        self._config = config
        self._main = main_root
        self._pid = pid
        meta = config["meta"]
        self.titles = {
            IMPORTER: meta["importer_title"],
            FILE_DIALOG: meta["file_dialog_title"],
            PROGRESS: meta["progress_title"],
        }
        self._roots: dict[int, PywinautoView] = {}
        self._controls: dict[tuple[str, int], PywinautoView] = {}

    def hwnd(self, window: str) -> int | None:
        if window == COLUMN_MENU:
            return self.menu_hwnd()
        title = self.titles[window]
        found = [
            c.hwnd
            for c in enumerate_windows()
            if c.pid == self._pid and c.title == title and not c.minimized and is_visible(c.hwnd)
        ]
        if len(found) > 1:
            raise ImporterError(f"Candata has {len(found)} windows titled {title!r} at once")
        return found[0] if found else None

    def menu_hwnd(self) -> int | None:
        found = [
            c.hwnd
            for c in enumerate_windows()
            if c.pid == self._pid and window_facts(c.hwnd)[:2] == (True, MENU_CLASS)
        ]
        if len(found) > 1:
            raise ImporterError(f"Candata has {len(found)} menus open at once")
        return found[0] if found else None

    def root(self, screen: str) -> tuple[PywinautoView, int]:
        if screen == "main":
            return self._main, 0
        hwnd = self.hwnd(screen)
        if hwnd is None:
            raise ImporterError(f"{self.titles[screen]!r} is not open")
        if hwnd not in self._roots:
            self._roots[hwnd] = PywinautoView(self._desktop.window(handle=hwnd).wrapper_object())
        return self._roots[hwnd], hwnd

    def control(self, name: str, *, fresh: bool = False):
        root, hwnd = self.root(self._config[name]["screen"])
        key = (name, hwnd)
        if fresh or key not in self._controls:
            try:
                self._controls[key] = resolve_control(root, name, self._config[name])
            except FieldCheckError as exc:
                # A stop, reported as FAIL: the action that needed it is not retried.
                raise ImporterError(f"cannot find {name}: {exc}") from exc
        return self._controls[key]._ctrl

    def read(self, name: str, fn):
        # Reads only: a control Candata rebuilt since it was cached is re-resolved
        # once. Clicks and keys are never retried.
        try:
            return fn(self.control(name))
        except ImporterError:
            raise
        except Exception:
            try:
                return fn(self.control(name, fresh=True))
            except ImporterError:
                raise
            except Exception as exc:
                raise ImporterError(f"cannot read {name}: {exc}") from exc


def _text(ctrl) -> str:
    if ctrl.element_info.control_type == "Edit":
        return str(ctrl.get_value())
    return ctrl.element_info.name or ""


def import_actions(ui: CandataUI) -> ImportActions:
    """pywinauto actions for src.rpa.importer, through `ui`."""

    def column_mapping() -> list[str]:
        root, _ = ui.root(IMPORTER)
        names = [v.name for v in walk(root) if v.control_type == "HeaderItem"]
        return names[1:] if names and names[0] == "" else names  # drop the row-number column

    def preview_rows() -> int:
        root, _ = ui.root(IMPORTER)
        return sum(1 for v in walk(root) if v.control_type == "ListItem")

    def open_column_menu(column: int) -> None:
        root, _ = ui.root(IMPORTER)
        headings = [v for v in walk(root) if v.control_type == "HeaderItem"]
        if headings and headings[0].name == "":
            headings = headings[1:]  # the row-number column
        if column >= len(headings):
            raise ImporterError(f"the preview has no column {column + 1}")
        headings[column]._ctrl.click_input()

    def choose_column(option: str) -> None:
        hwnd = ui.menu_hwnd()
        if hwnd is None:
            raise ImporterError("the column menu closed before an option was chosen")
        menu = PywinautoView(ui._desktop.window(handle=hwnd).wrapper_object())
        items = [v for v in walk(menu) if v.control_type == "MenuItem" and v.name == option]
        if len(items) != 1:
            raise ImporterError(
                f"the column menu has {len(items)} option(s) named {option!r}: "
                "close it by hand, then click Cancel"
            )
        items[0]._ctrl.click_input()

    return ImportActions(
        window_open=lambda window: ui.hwnd(window) is not None,
        is_enabled=lambda name: ui.read(name, lambda c: c.is_enabled()),
        click=lambda name: ui.control(name).click_input(),
        select_all=lambda name: ui.control(name).type_keys("^a"),
        type_keys=lambda name, chunk: ui.control(name).type_keys(chunk, with_spaces=True),
        read_text=lambda name: ui.read(name, _text),
        column_mapping=column_mapping,
        preview_rows=preview_rows,
        open_column_menu=open_column_menu,
        choose_column=choose_column,
    )


def import_settings(settings: dict, config: dict) -> ImportSettings:
    """What to type into Details Importer: settings.toml `[import]`, and the column
    mapping from config/import_controls.toml. Raises `ConfigError` if a key is missing
    or Skip Rows Top is not a whole number."""
    section = settings.get("import", {})
    missing = [key for key in ("skip_top_rows", *IMPORT_DEFAULT_FIELDS) if key not in section]
    if missing:
        raise ConfigError(f"config/settings.toml [import] is missing {', '.join(missing)}")
    skip = section["skip_top_rows"]
    if isinstance(skip, bool) or not isinstance(skip, int) or skip < 0:
        raise ConfigError(
            f"config/settings.toml [import].skip_top_rows must be a whole number "
            f"(0 or more), not {skip!r}"
        )
    mapping = config.get("meta", {}).get("column_mapping")
    if (
        not isinstance(mapping, list)
        or not mapping
        or not all(isinstance(option, str) and option.strip() for option in mapping)
    ):
        raise ConfigError(
            "config/import_controls.toml [meta].column_mapping must be a list of "
            f"Candata column options (non-empty text), not {mapping!r}"
        )
    return ImportSettings(
        skip_top_rows=skip,
        defaults=tuple((field, str(section[field])) for field in IMPORT_DEFAULT_FIELDS),
        column_mapping=tuple(mapping),
    )


def candata_windows(pid: int) -> list[WindowId]:
    """Candata's visible, not minimized top-level windows."""
    return [
        WindowId(c.hwnd, c.title)
        for c in enumerate_windows()
        if c.pid == pid and not c.minimized and is_visible(c.hwnd)
    ]


def save_screenshot(path: Path, *, say: Callable[[str], None] = print) -> bool:
    """Whether the screenshot was saved. Never in the way of the stop it illustrates:
    a screenshot that cannot be saved is reported, and the run still stops."""
    try:
        import pyautogui

        path.parent.mkdir(parents=True, exist_ok=True)
        pyautogui.screenshot(str(path))
    except Exception as exc:
        say(f"Could not save the screenshot to {path}: {exc}")
        return False
    return True


def popup_check(
    guard: SafetyGuard,
    pid: int,
    expected_windows: list[str],
    screenshot_path: Path,
    *,
    import_titles: dict[str, str] | None = None,
    say: Callable[[str], None] = print,
) -> Callable[[], None]:
    """`check_popups` for the fillers and `import_lines`: stops the run, with a
    screenshot, for any of Candata's windows the `PopupPolicy` rejects. The windows
    open when this is called are the baseline. `import_titles` (CandataUI.titles)
    also allows the import's own dialogs; leave it out for the field stages."""
    titles = import_titles or {}
    policy = PopupPolicy(
        {w.hwnd for w in candata_windows(pid)},
        set(expected_windows) | set(titles.values()),
        importer_title=titles.get(IMPORTER),
        file_dialog_title=titles.get(FILE_DIALOG),
        single_use_titles={titles[k] for k in (IMPORTER, FILE_DIALOG) if k in titles},
        facts=window_facts,
    )

    def check_popups() -> None:
        current = candata_windows(pid)
        bad = {w.hwnd for w in policy.unexpected(current)}
        for hwnd in bad:
            say(f"unexpected window: {describe(hwnd)}")
        guard.check_for_unknown_windows(
            lambda window: window.hwnd not in bad,
            list_windows=lambda: current,
            screenshot=lambda path: save_screenshot(Path(path), say=say),
            screenshot_path=str(screenshot_path),
        )

    return check_popups


# -- main.py fill ------------------------------------------------------------------


def find_candata(process: str = CANDATA_PROCESS):
    """Candata's main window, picked the way the dry-run tools pick it by default
    (any titled window of a process whose exe matches `process`, restored ones
    first), leaving out owned windows: Details Importer and other dialogs are owned
    by the main window, which itself has no owner. Raises `CandataNotFound` if there
    is none, if it is minimized, or if more than one window could be it."""
    args = SimpleNamespace(handle=None, title=".", process=process)
    unowned = [c for c in enumerate_windows() if window_facts(c.hwnd)[2] == 0]
    target, others = pick_target(args, unowned)
    if target is None:
        raise CandataNotFound(f"no Candata window found (process /{process}/): start Candata")
    if target.minimized:
        raise CandataNotFound("the Candata window is minimized: restore it and run fill again")
    rivals = [c for c in others if c.pid == target.pid and not c.minimized]
    if rivals:
        titles = ", ".join(repr(c.title) for c in [target, *rivals])
        raise CandataNotFound(
            f"more than one Candata window could be the main one ({titles}): close the "
            "others and run fill again"
        )
    return target


def connect(
    settings: dict,
    import_config: dict,
    output_dir: Path,
    *,
    say: Callable[[str], None] = print,
    confirm: Callable[[str], str] = input,
) -> tuple[SafetyGuard, Steps]:
    """Find Candata and build the `SafetyGuard` and real `Steps` for `run_fill`.
    Raises `CandataNotFound`, or ImportError if pywinauto is not installed."""
    import pywinauto

    target = find_candata()
    say(f"Candata: pid {target.pid}, hwnd={target.hwnd:#x}, {target.title}")
    backend = import_config["meta"].get("backend", "uia")
    desktop = pywinauto.Desktop(backend=backend)
    timeouts = settings.get("timeouts", {})
    control_wait = timeouts.get("control_wait_seconds", 10)
    import_wait = timeouts.get("import_wait_seconds", 60)
    focus_wait = timeouts.get("focus_wait_seconds", 30)
    guard = SafetyGuard(target.pid)

    def main_root() -> PywinautoView:
        return PywinautoView(desktop.window(handle=target.hwnd).wrapper_object())

    def bring_to_front() -> PywinautoView:
        wait_for_focus(guard, target.pid, focus_wait, say=say)
        guard.check_focus()
        return main_root()

    expected_windows = settings.get("rpa", {}).get("expected_windows", [])
    screenshots = output_dir / "screenshots"

    def stage_popup_check(stage: str) -> Callable[[], None]:
        return popup_check(
            guard, target.pid, expected_windows, screenshots / f"fill_popup_{stage}.png", say=say
        )

    def run_import(
        xlsx: Path, expected_rows: int, expected_total: float | None, on_ok: Callable[[], None]
    ) -> int:
        ui = CandataUI(pywinauto, import_config, main_root(), target.pid, backend)
        check_popups = popup_check(
            guard,
            target.pid,
            expected_windows,
            screenshots / "fill_popup_import.png",
            import_titles=ui.titles,
            say=say,
        )
        return import_lines(
            guard,
            import_actions(ui),
            xlsx,
            expected_rows,
            import_settings(settings, import_config),
            expected_total=expected_total,
            dialog_wait_seconds=control_wait,
            import_wait_seconds=import_wait,
            check_popups=check_popups,
            on_ok=on_ok,
        )

    steps = Steps(
        say=say,
        confirm=confirm,
        bring_to_front=bring_to_front,
        popup_check=stage_popup_check,
        text_actions=lambda name: text_field_actions(),
        autocomplete_actions=lambda name: autocomplete_actions(backend, target.pid),
        import_lines=run_import,
        wait_seconds=control_wait,
    )
    return guard, steps
