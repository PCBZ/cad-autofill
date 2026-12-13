"""Dry run src.rpa.importer against Candata (issue #22): import one shipment's
invoice_lines.xlsx into an empty CCI and verify it against shipment.json.

Reads config/import_controls.toml (where each control is) and config/settings.toml
`[import]` (Skip Rows Top and the three defaults to type). The importer and its file
dialog are owned by Candata's main window, so UIA does not list them as top-level
windows: they are found by title among Candata's own top-level win32 windows.

A window that appears mid-import and is neither one Candata already had open, nor
one of the two import dialogs, nor in `[rpa] expected_windows`, is treated as
unexpected: a screenshot goes to output/<shipment>/screenshots/ and the run stops,
rather than reporting PASS or FAIL for whatever happened to be on screen.

Usage
-----
Check the config first (read-only, never clicks or types):
    python tools/demo_import.py --check-only
  with Candata on a CCI's Details tab; open the importer (and its Browse... dialog)
  by hand first to check their controls too, then Cancel them.

Rehearsal on an entry that must not change (adds, deletes and saves nothing):
    python tools/demo_import.py --output-dir output/<shipment> --stop-before-ok
  with Candata on an empty CCI's Details tab: every step up to the importer's preview
  runs, then Cancel is clicked instead of OK and the CCI's Lines count is re-checked.
  For a hand-made xlsx instead of `main.py extract` output:
    python tools/demo_import.py --xlsx <file.xlsx> --expected-rows <N> --stop-before-ok

Dry run:
1. `python main.py extract <shipment>`, so output/<shipment>/invoice_lines.xlsx and
   shipment.json both exist.
2. Open Candata on a NEW entry's CCI -> Details tab, with an empty CCI (Import must
   be enabled). Never save the entry.
3. Run:
       python tools/demo_import.py --output-dir output/<shipment>
4. Check the imported rows, then close the entry WITHOUT SAVING.

Reports PASS/FAIL, counts only (no shipment values), to copy into issue #22.
"""

import argparse
import json
import sys
import tomllib
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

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
from src.rpa.locate import (
    ConfigError,
    FieldCheckError,
    PywinautoView,
    check_screen,
    load_config,
    resolve_control,
    walk,
)
from src.rpa.safety import SafetyGuard, StopRun, WindowId
from tools.dry_run_common import find_target, print_results, read_toml, wait_for_focus
from tools.scan_candata_controls import enumerate_windows

# Duplicated from src.excel_writer.FILE_NAME rather than imported: excel_writer needs
# requirements-extract.txt, which the Candata (fill-only) machine does not install.
FILE_NAME = "invoice_lines.xlsx"
DEFAULT_CONFIG = Path("config/import_controls.toml")
DEFAULT_SETTINGS = Path("config/settings.toml")
DEFAULT_FIELDS = ("default_vfd", "default_tariff_treatment", "default_country_of_origin")
# Windows' own hover tooltips, the file dialog's File name autocomplete list (which
# opens while a path is typed), and the drop shadow Windows draws under such a list
# (an unowned window that takes no input): never a dialog to answer.
NOT_POPUP_CLASSES = {"tooltips_class32", "Auto-Suggest Dropdown", "SysShadow"}
DIALOG_CLASS = "#32770"  # every Windows message box and dialog box
# A Windows popup menu: what a preview column heading in Details Importer opens.
MENU_CLASS = "#32768"
GW_OWNER = 4


def _window_facts(hwnd: int) -> tuple[bool, str, int]:
    """(visible, class name, owner hwnd) of a top-level window."""
    import ctypes

    user32 = ctypes.windll.user32
    cls = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, cls, 256)
    return bool(user32.IsWindowVisible(hwnd)), cls.value, user32.GetWindow(hwnd, GW_OWNER) or 0


def _visible(hwnd: int) -> bool:
    return _window_facts(hwnd)[0]


def _describe(hwnd: int) -> str:
    visible, cls, owner = _window_facts(hwnd)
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
    """

    def __init__(
        self,
        baseline_hwnds: set[int],
        allowed_titles: set[str],
        *,
        importer_title: str,
        file_dialog_title: str,
        single_use_titles: set[str],
        facts=_window_facts,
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
        file_dialog = [w.hwnd for w in current if w.title == self.file_dialog_title]
        file_dialog_hwnd = file_dialog[0] if len(file_dialog) == 1 else None
        importer_open = title_counts[self.importer_title] > 0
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
            if c.pid == self._pid and c.title == title and not c.minimized and _visible(c.hwnd)
        ]
        if len(found) > 1:
            raise ImporterError(f"Candata has {len(found)} windows titled {title!r} at once")
        return found[0] if found else None

    def menu_hwnd(self) -> int | None:
        found = [
            c.hwnd
            for c in enumerate_windows()
            if c.pid == self._pid and _window_facts(c.hwnd)[:2] == (True, MENU_CLASS)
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


def _actions(ui: CandataUI) -> ImportActions:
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


def _check_only(ui: CandataUI, config: dict) -> int:
    results = []
    for screen in ("main", IMPORTER, FILE_DIALOG):
        if screen != "main" and ui.hwnd(screen) is None:
            print(f"{ui.titles[screen]!r} is not open: its controls were not checked")
            continue
        root, _ = ui.root(screen)
        for r in check_screen(root, config, screen):
            results.append((r.field, f"{r.status} ({r.detail})"))
    for field, status in results:
        print(f"  {field:28} {status}")
    return 0 if all(s.startswith("found") for _, s in results) else 1


def parse_args(argv=None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--output-dir", type=Path, help="output/<shipment> from `main.py extract`")
    p.add_argument(
        "--xlsx",
        type=Path,
        help="import this xlsx instead (e.g. a hand-made one); needs --expected-rows",
    )
    p.add_argument(
        "--expected-rows", type=int, help="data rows in --xlsx, not counting the heading row"
    )
    p.add_argument(
        "--check-only",
        action="store_true",
        help="only locate the controls in the windows open now; never clicks or types",
    )
    p.add_argument(
        "--stop-before-ok",
        action="store_true",
        help="run every step and check up to the preview, then click Cancel, not OK: "
        "nothing is added to the entry",
    )
    p.add_argument(
        "--config", type=Path, default=DEFAULT_CONFIG, help="path to import_controls.toml"
    )
    p.add_argument("--settings", type=Path, default=DEFAULT_SETTINGS, help="path to settings.toml")
    p.add_argument(
        "--title", default=".", help="window title regex, case-insensitive (default: any)"
    )
    p.add_argument("--process", default="candata", help="process exe name regex (default: candata)")
    p.add_argument(
        "--handle",
        default=None,
        type=lambda s: int(s, 0),
        help="exact window handle (decimal or 0x hex)",
    )
    args = p.parse_args(argv)
    if args.xlsx and args.output_dir:
        p.error("give either --output-dir or --xlsx, not both")
    if args.xlsx and args.expected_rows is None:
        p.error("--xlsx needs --expected-rows")
    if not args.check_only and not args.xlsx and args.output_dir is None:
        p.error("--output-dir (or --xlsx) is required unless --check-only")
    return args


def _import_settings(settings: dict, config: dict) -> ImportSettings:
    section = settings.get("import", {})
    missing = [key for key in ("skip_top_rows", *DEFAULT_FIELDS) if key not in section]
    if missing:
        raise ConfigError(f"config/settings.toml [import] is missing {', '.join(missing)}")
    skip = section["skip_top_rows"]
    if isinstance(skip, bool) or not isinstance(skip, int) or skip < 0:
        raise ConfigError(
            f"config/settings.toml [import].skip_top_rows must be a whole number "
            f"(0 or more), not {skip!r}"
        )
    return ImportSettings(
        skip_top_rows=skip,
        defaults=tuple((field, str(section[field])) for field in DEFAULT_FIELDS),
        column_mapping=tuple(config["meta"]["column_mapping"]),
    )


def main(argv=None) -> int:
    if sys.platform != "win32":
        print("This script must run on Windows, on the machine where Candata runs.")
        return 1
    args = parse_args(argv)
    try:
        import pywinauto
    except ImportError:
        print("pywinauto is not installed. Run: pip install pywinauto")
        return 1

    try:
        config = load_config(args.config)
        settings = read_toml(args.settings)
        import_settings = _import_settings(settings, config)
    except (OSError, tomllib.TOMLDecodeError, ConfigError, KeyError) as exc:
        print(f"Could not read the config: {exc}")
        return 1

    target, code = find_target(args)
    if target is None:
        return code
    backend = config["meta"].get("backend", "uia")
    main_root = PywinautoView(
        pywinauto.Desktop(backend=backend).window(handle=target.hwnd).wrapper_object()
    )
    ui = CandataUI(pywinauto, config, main_root, target.pid, backend)
    if args.check_only:
        return _check_only(ui, config)

    if args.xlsx:
        # A hand-made file: no shipment.json, so no total to check.
        xlsx, expected_rows, expected_total = args.xlsx, args.expected_rows, None
        screenshots = Path("output") / "demo_import" / "screenshots"
    else:
        xlsx = args.output_dir / FILE_NAME
        shipment_path = args.output_dir / "shipment.json"
        try:
            lines = json.loads(shipment_path.read_text(encoding="utf-8")).get("lines", [])
        except (OSError, ValueError) as exc:
            print(f"Could not read {shipment_path}: {exc}")
            return 1
        expected_rows = len(lines)
        expected_total = round(sum(float(line["amount"]) for line in lines), 2)
        screenshots = args.output_dir / "screenshots"

    control_wait = settings.get("timeouts", {}).get("control_wait_seconds", 10)
    import_wait = settings.get("timeouts", {}).get("import_wait_seconds", 60)

    def list_windows() -> list[WindowId]:
        return [
            WindowId(c.hwnd, c.title)
            for c in enumerate_windows()
            if c.pid == target.pid and not c.minimized and _visible(c.hwnd)
        ]

    def screenshot(path: str) -> None:
        # Never in the way of the stop it illustrates: a screenshot that cannot be
        # saved is reported, and the run still stops on the popup.
        try:
            import pyautogui

            Path(path).parent.mkdir(parents=True, exist_ok=True)
            pyautogui.screenshot(path)
        except Exception as exc:
            print(f"Could not save the popup screenshot to {path}: {exc}")

    results: list[tuple[str, str]] = []
    unexpected: list[
        str
    ] = []  # described as found, since a popup may be gone by the time a person looks
    guard = SafetyGuard(target.pid)
    try:
        with guard:
            wait_for_focus(guard, target.pid)
            guard.check_focus()

            policy = PopupPolicy(
                {w.hwnd for w in list_windows()},
                set(settings.get("rpa", {}).get("expected_windows", [])) | set(ui.titles.values()),
                importer_title=ui.titles[IMPORTER],
                file_dialog_title=ui.titles[FILE_DIALOG],
                single_use_titles={ui.titles[IMPORTER], ui.titles[FILE_DIALOG]},
            )

            def check_popups() -> None:
                current = list_windows()
                bad = {w.hwnd for w in policy.unexpected(current)}
                unexpected.extend(_describe(hwnd) for hwnd in bad)
                guard.check_for_unknown_windows(
                    lambda window: window.hwnd not in bad,
                    list_windows=lambda: current,
                    screenshot=screenshot,
                    screenshot_path=str(screenshots / "demo_import_popup.png"),
                )

            try:
                imported = import_lines(
                    guard,
                    _actions(ui),
                    xlsx,
                    expected_rows,
                    import_settings,
                    expected_total=expected_total,
                    dialog_wait_seconds=control_wait,
                    import_wait_seconds=import_wait,
                    check_popups=check_popups,
                    stop_before_ok=args.stop_before_ok,
                )
                if args.stop_before_ok:
                    outcome = (
                        f"PASS (stopped before OK): preview showed {imported} row(s); "
                        "Cancel clicked, Lines unchanged"
                    )
                else:
                    checked = "Lines" if expected_total is None else "Lines and Total Amount"
                    outcome = f"PASS: imported {imported} row(s), {checked} match"
                    if expected_total is None:
                        outcome += " (no shipment.json: Total Amount not checked)"
                results.append((FILE_NAME, outcome))
            except ImporterError as exc:
                results.append((FILE_NAME, f"FAIL: {exc}"))
    except StopRun as exc:
        print(f"Stopped: {exc}")
        for description in unexpected:
            print(f"  unexpected window: {description}")
        return 4

    return print_results("import", 22, results)


if __name__ == "__main__":
    raise SystemExit(main())
