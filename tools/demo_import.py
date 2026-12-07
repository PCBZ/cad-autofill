"""Dry run src.rpa.importer against Candata (issue #22): import one shipment's
invoice_lines.xlsx and verify the imported row count against shipment.json.

Needs config/import_controls.toml, which this repo does not ship yet -- create
it after step 2 of issue #22 (scan the import button, the file dialog and
where Candata shows the imported row count with
`python tools/scan_candata_controls.py --screen invoice` and `--screen
import_dialog`), in the same `[meta]`/field-locator shape as
config/header_fields.toml (`src/rpa/locate.py` reads both the same way):

    [meta]
    schema_version = 1
    status = "draft"
    backend = "uia"
    dialog_title = "Open"          # the file dialog's exact window title

    [import_button]
    screen = "invoice"
    locator = { title = "...", control_type = "Button" }

    [path_box]
    screen = "import_dialog"
    locator = { title = "...", control_type = "Edit" }

    [open_button]
    screen = "import_dialog"
    locator = { title = "...", control_type = "Button" }

    [row_count]
    screen = "invoice"
    locator = { title = "...", control_type = "..." }

Add the dialog's title (config/import_controls.toml's `dialog_title`, and any
import-result dialog) to `[rpa] expected_windows` in config/settings.toml too.

This script looks up the file dialog scoped to Candata's own process ID
(`process=target.pid`), assuming the dialog runs in-process (true for a
standard native "File Open" dialog, e.g. via IFileDialog). Confirm this on
the real machine during step 2: if the dialog never seems to appear even
though it visibly is, it may run in a separate process, and the `process=`
filter in `_pywinauto_actions` needs removing or adjusting.

A window that appears mid-import and is neither one Candata already had open
nor in that list (any other Candata dialog, an error popup, ...) is treated
as unexpected: a screenshot goes to output/<shipment>/screenshots/ and the run
stops, rather than reporting PASS or FAIL for whatever the row count happened
to read.

Usage
-----
1. Run `python main.py extract <shipment>` first, so
   output/<shipment>/invoice_lines.xlsx and shipment.json both exist.
2. Open Candata on a NEW entry's invoice screen. Never save it.
3. Run:
       python tools/demo_import.py --output-dir output/<shipment>
4. Check Candata's imported rows, then close the entry WITHOUT SAVING.

Reports PASS/FAIL, counts only (no shipment values), to copy into issue #22.
"""

import argparse
import json
import sys
import tomllib
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.rpa.importer import ImportActions, ImporterError, import_lines
from src.rpa.locate import ConfigError, PywinautoView, load_config, resolve_control
from src.rpa.safety import SafetyGuard, StopRun
from tools.dry_run_common import find_target, print_results, read_toml, wait_for_focus
from tools.scan_candata_controls import enumerate_windows

# Duplicated from src.excel_writer.FILE_NAME rather than imported: excel_writer imports
# openpyxl, which the Candata (fill-only) machine's requirements-fill.txt does not
# install, and this script must still run there.
FILE_NAME = "invoice_lines.xlsx"
DEFAULT_CONFIG = Path("config/import_controls.toml")
DEFAULT_SETTINGS = Path("config/settings.toml")


def _pywinauto_actions(
    config: dict, main_root: PywinautoView, dialog_backend: str, dialog_title: str, target_pid: int
):
    import pywinauto

    dialog_spec = pywinauto.Desktop(backend=dialog_backend).window(
        title=dialog_title, process=target_pid
    )
    state: dict[str, object] = {"root": None}

    def dialog_is_open() -> bool:
        try:
            exists = dialog_spec.exists()
        except pywinauto.ElementAmbiguousError as exc:
            # Candata itself somehow has two windows with this title at once; a
            # person needs to look, same as any other unexpected UI state.
            raise ImporterError(f"more than one window titled {dialog_title!r}: {exc}") from exc
        state["root"] = PywinautoView(dialog_spec.wrapper_object()) if exists else None
        return exists

    def _dialog_control(name: str):
        root = state["root"]
        if root is None:
            raise ImporterError("the file dialog is not open")
        return resolve_control(root, name, config[name])

    def click_import_button():
        resolve_control(main_root, "import_button", config["import_button"])._ctrl.click_input()

    def click_path_box():
        _dialog_control("path_box")._ctrl.click_input()

    def select_all_path():
        _dialog_control("path_box")._ctrl.type_keys("^a")

    def type_keys(chunk: str):
        _dialog_control("path_box")._ctrl.type_keys(chunk, with_spaces=True)

    def read_path() -> str:
        try:
            return str(_dialog_control("path_box")._ctrl.get_value())
        except Exception:
            return _dialog_control("path_box")._ctrl.window_text()

    def click_open():
        _dialog_control("open_button")._ctrl.click_input()

    def read_row_count():
        try:
            text = resolve_control(main_root, "row_count", config["row_count"])._ctrl.window_text()
        except Exception:
            return None
        text = text.strip()
        return int(text) if text.isdigit() else None

    return ImportActions(
        click_import_button=click_import_button,
        dialog_is_open=dialog_is_open,
        click_path_box=click_path_box,
        select_all_path=select_all_path,
        type_keys=type_keys,
        read_path=read_path,
        click_open=click_open,
        read_row_count=read_row_count,
    )


def parse_args(argv=None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument(
        "--output-dir", type=Path, required=True, help="output/<shipment> from `main.py extract`"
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
    return p.parse_args(argv)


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
    except (OSError, tomllib.TOMLDecodeError, ConfigError) as exc:
        print(f"Could not read {args.config}: {exc}")
        print(__doc__)
        return 1
    try:
        settings = read_toml(args.settings)
    except (OSError, tomllib.TOMLDecodeError):
        settings = {}

    xlsx = args.output_dir / FILE_NAME
    shipment_path = args.output_dir / "shipment.json"
    try:
        shipment = json.loads(shipment_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"Could not read {shipment_path}: {exc}")
        return 1
    expected_rows = len(shipment.get("lines", []))

    target, code = find_target(args)
    if target is None:
        return code

    backend = config.get("meta", {}).get("backend", "uia")
    dialog_title = config.get("meta", {}).get("dialog_title")
    if not dialog_title:
        print(f"{args.config}: [meta] dialog_title is not set")
        return 1
    control_wait = settings.get("timeouts", {}).get("control_wait_seconds", 10)
    import_wait = settings.get("timeouts", {}).get("import_wait_seconds", 60)
    screenshots = args.output_dir / "screenshots"

    def list_titles() -> list[str]:
        return [c.title for c in enumerate_windows() if c.pid == target.pid and not c.minimized]

    def screenshot(path: str) -> None:
        import pyautogui

        pyautogui.screenshot(path)

    results: list[tuple[str, str]] = []
    guard = SafetyGuard(target.pid)
    try:
        with guard:
            spec = pywinauto.Desktop(backend=backend).window(handle=target.hwnd)
            spec.wait("exists ready", timeout=control_wait)
            wrapper = spec.wrapper_object()
            wait_for_focus(guard, target.pid)
            guard.check_focus()
            main_root = PywinautoView(wrapper)

            # Allowed windows: whatever Candata already has open (a baseline snapshot,
            # taken right before the first click, same as
            # tools/check_candata_fields.py -- this does not depend on knowing
            # Candata's exact window titles ahead of time), plus config/settings.toml's
            # own list, plus the file dialog this run itself expects to open.
            #
            # Counted, not just a set: a title is checked by itself (SafetyGuard.
            # check_for_unknown_windows takes titles, not window identities -- the same
            # limitation tools/check_candata_fields.py has), so a *second* window
            # reusing a baseline title would otherwise pass unnoticed; this at least
            # catches one baseline title appearing more times in one check than it did
            # in the baseline. It does not catch a popup that reuses one of
            # [rpa] expected_windows' or dialog_title's names exactly -- those stay
            # allowed at any count on purpose, since the whole point of
            # [rpa] expected_windows is "this title is always fine, however often it
            # appears." Closing that gap needs SafetyGuard.check_for_unknown_windows to
            # key on window identity (hwnd/pid), not title; that is a shared-safety.py
            # change beyond this issue's scope (tracked separately).
            baseline_counts = Counter(list_titles())
            always_allowed = set(settings.get("rpa", {}).get("expected_windows", [])) | {
                dialog_title
            }

            def check_popups() -> None:
                # Fresh each call: this counts one check_for_unknown_windows snapshot's
                # titles, not a running total across the whole import (every expected
                # window is present on every poll; a cumulative count would eventually
                # flag it).
                seen: Counter[str] = Counter()

                def is_expected(title: str) -> bool:
                    if title in always_allowed:
                        return True
                    seen[title] += 1
                    return seen[title] <= baseline_counts[title]

                screenshots.mkdir(parents=True, exist_ok=True)
                guard.check_for_unknown_windows(
                    is_expected,
                    list_titles=list_titles,
                    screenshot=screenshot,
                    screenshot_path=str(screenshots / "demo_import_popup.png"),
                )

            actions = _pywinauto_actions(config, main_root, backend, dialog_title, target.pid)
            try:
                imported = import_lines(
                    guard,
                    actions,
                    xlsx,
                    expected_rows,
                    dialog_wait_seconds=control_wait,
                    import_wait_seconds=import_wait,
                    check_popups=check_popups,
                )
                results.append(("invoice_lines.xlsx", f"PASS: imported {imported} row(s)"))
            except ImporterError as exc:
                results.append(("invoice_lines.xlsx", f"FAIL: {exc}"))
    except StopRun as exc:
        print(f"Stopped: {exc}")
        return 4

    return print_results("import", 22, results)


if __name__ == "__main__":
    raise SystemExit(main())
