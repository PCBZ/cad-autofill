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
from dataclasses import dataclass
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

    One exception is time-boxed (issue #82): once Details Importer's OK has been
    clicked, Candata briefly shows an untitled dialog owned by its main window while
    it imports. While `importing` is set (from just before OK until the import is
    checked and that dialog has closed), such a window passes: no title, dialog
    class, owner `main_hwnd`. At any other time it is unexpected like any other.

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
        main_hwnd: int | None = None,
        facts=window_facts,
    ):
        self.baseline_hwnds = baseline_hwnds
        self.main_hwnd = main_hwnd
        self.importing = False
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
        if self.importing and self._import_dialog(window, cls, owner):
            return True
        if importer_open and cls == MENU_CLASS:
            return True
        if file_dialog_hwnd is not None and owner == file_dialog_hwnd and cls != DIALOG_CLASS:
            return True
        if window.title not in self.allowed_titles or title_counts[window.title] != 1:
            return False
        if window.title in self.single_use_titles:
            return self._first_hwnd.setdefault(window.title, window.hwnd) == window.hwnd
        return True

    def _import_dialog(self, window: WindowId, cls: str, owner: int) -> bool:
        return (
            self.main_hwnd is not None
            and window.title == ""
            and cls == DIALOG_CLASS
            and owner == self.main_hwnd
        )

    def facts(self, hwnd: int) -> tuple[bool, str, int]:
        return self._facts(hwnd)

    def import_dialogs(self, current: list[WindowId]) -> list[WindowId]:
        """The visible windows in `current` shaped like Candata's untitled import
        dialog (issue #82), whether or not one is allowed right now."""
        found = []
        for window in current:
            if window.hwnd in self.baseline_hwnds:
                continue
            visible, cls, owner = self._facts(window.hwnd)
            if visible and self._import_dialog(window, cls, owner):
                found.append(window)
        return found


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


@dataclass
class SeenWindow:
    """A window `PopupCheck` saw during an import; times in seconds after OK."""

    title: str
    cls: str
    owner: int
    first: float
    last: float
    times: int = 1


class PopupCheck:
    """`check_popups` for the fillers and `import_lines`: stops the run, with a
    screenshot, for any of Candata's windows the `PopupPolicy` rejects.

    While an import is under way (`import_started` to `import_finished`), it also
    notes every window it sees that was not open at the start -- title, class, owner,
    and when it was first and last seen after OK -- for `seen_after_ok` (issue #82):
    a short-lived window may be gone before a person can look.
    """

    def __init__(
        self,
        guard: SafetyGuard,
        pid: int,
        policy: PopupPolicy,
        screenshot_path: Path,
        *,
        say: Callable[[str], None] = print,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.guard = guard
        self.pid = pid
        self.policy = policy
        self.screenshot_path = screenshot_path
        self._say = say
        self._clock = clock
        self._ok_at: float | None = None
        self._seen: dict[int, SeenWindow] = {}

    def __call__(self) -> None:
        current = candata_windows(self.pid)
        if self.policy.importing:
            self._note(current)
        bad = {w.hwnd for w in self.policy.unexpected(current)}
        for hwnd in bad:
            self._say(f"unexpected window: {describe(hwnd)}")
        self.guard.check_for_unknown_windows(
            lambda window: window.hwnd not in bad,
            list_windows=lambda: current,
            screenshot=lambda path: save_screenshot(Path(path), say=self._say),
            screenshot_path=str(self.screenshot_path),
        )

    def _note(self, current: list[WindowId]) -> None:
        after_ok = self._clock() - (self._ok_at or 0.0)
        for window in current:
            if window.hwnd in self.policy.baseline_hwnds:
                continue
            seen = self._seen.get(window.hwnd)
            if seen is None:
                _, cls, owner = self.policy.facts(window.hwnd)
                self._seen[window.hwnd] = SeenWindow(window.title, cls, owner, after_ok, after_ok)
            else:
                seen.last = after_ok
                seen.times += 1

    def import_started(self) -> None:
        """OK is about to be clicked: Candata's untitled import dialog may show."""
        self._ok_at = self._clock()
        self.policy.importing = True

    def import_finished(self) -> None:
        """The import is checked and its dialog has closed: no longer allowed."""
        self.policy.importing = False

    @property
    def ok_clicked(self) -> bool:
        return self._ok_at is not None

    def import_dialog_open(self) -> bool:
        return bool(self.policy.import_dialogs(candata_windows(self.pid)))

    def seen_after_ok(self) -> list[str]:
        """One line per window seen during the import, in the order first seen."""
        lines = []
        for hwnd, seen in self._seen.items():
            if seen.owner == self.policy.main_hwnd:
                owner = "the Candata main window"
            else:
                owner = f"{seen.owner:#x}"
            lines.append(
                f"hwnd={hwnd:#x} title={seen.title!r} class={seen.cls!r} owner={owner}, "
                f"seen {seen.first:.1f}-{seen.last:.1f} s after OK ({seen.times} check(s))"
            )
        return lines


def popup_check(
    guard: SafetyGuard,
    pid: int,
    expected_windows: list[str],
    screenshot_path: Path,
    *,
    import_titles: dict[str, str] | None = None,
    main_hwnd: int | None = None,
    say: Callable[[str], None] = print,
    clock: Callable[[], float] = time.monotonic,
) -> PopupCheck:
    """A `PopupCheck` whose baseline is the windows open now. `import_titles`
    (CandataUI.titles) also allows the import's own dialogs, and `main_hwnd`
    (Candata's main window) its untitled dialog after OK; leave both out for the
    field stages."""
    titles = import_titles or {}
    policy = PopupPolicy(
        {w.hwnd for w in candata_windows(pid)},
        set(expected_windows) | set(titles.values()),
        importer_title=titles.get(IMPORTER),
        file_dialog_title=titles.get(FILE_DIALOG),
        single_use_titles={titles[k] for k in (IMPORTER, FILE_DIALOG) if k in titles},
        main_hwnd=main_hwnd,
        facts=window_facts,
    )
    return PopupCheck(guard, pid, policy, screenshot_path, say=say, clock=clock)


def import_with_checks(
    guard: SafetyGuard,
    ui: CandataUI,
    target,
    xlsx: Path,
    expected_rows: int,
    settings: ImportSettings,
    *,
    expected_windows: list[str],
    screenshot_path: Path,
    expected_total: float | None,
    dialog_wait_seconds: float,
    import_wait_seconds: float,
    stop_before_ok: bool = False,
    on_ok: Callable[[], None] = lambda: None,
    say: Callable[[str], None] = print,
) -> int:
    """`import_lines` with the popup check it needs, for Candata's main window
    `target` (its `pid` and `hwnd`): the one way `main.py fill` and
    tools/demo_import.py run an import.

    From just before OK, Candata's untitled import dialog may show (issue #82).
    Once the import is checked, this waits up to `dialog_wait_seconds` for that
    dialog to close, then checks once more with it no longer allowed, so one that
    stays open still stops the run. Every window seen after OK is printed, whether
    the import passed or stopped.
    """
    check = popup_check(
        guard,
        target.pid,
        expected_windows,
        screenshot_path,
        import_titles=ui.titles,
        main_hwnd=target.hwnd,
        say=say,
    )

    def ok_clicked() -> None:
        check.import_started()
        on_ok()

    try:
        imported = import_lines(
            guard,
            import_actions(ui),
            xlsx,
            expected_rows,
            settings,
            expected_total=expected_total,
            dialog_wait_seconds=dialog_wait_seconds,
            import_wait_seconds=import_wait_seconds,
            check_popups=check,
            stop_before_ok=stop_before_ok,
            on_ok=ok_clicked,
        )
        if check.ok_clicked:
            guard.wait_until(
                lambda: (check(), not check.import_dialog_open())[-1],
                timeout=dialog_wait_seconds,
                what="Candata's untitled import window to close",
            )
            check.import_finished()
            check()
        return imported
    finally:
        if check.ok_clicked:
            seen = check.seen_after_ok()
            if not seen:
                say("Windows seen after OK: none besides those open before")
            for line in seen:
                say(f"Window seen after OK: {line}")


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
        return import_with_checks(
            guard,
            CandataUI(pywinauto, import_config, main_root(), target.pid, backend),
            target,
            xlsx,
            expected_rows,
            import_settings(settings, import_config),
            expected_windows=expected_windows,
            screenshot_path=screenshots / "fill_popup_import.png",
            expected_total=expected_total,
            dialog_wait_seconds=control_wait,
            import_wait_seconds=import_wait,
            on_ok=on_ok,
            say=say,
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
