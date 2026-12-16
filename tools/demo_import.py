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
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.fill import XLSX_FILE as FILE_NAME
from src.rpa.importer import FILE_DIALOG, IMPORTER, ImporterError, import_lines
from src.rpa.locate import ConfigError, PywinautoView, check_screen, load_config
from src.rpa.safety import SafetyGuard, StopRun
from src.rpa.windows import CandataUI, import_actions, import_settings, popup_check
from tools.dry_run_common import find_target, print_results, read_toml, wait_for_focus

DEFAULT_CONFIG = Path("config/import_controls.toml")
DEFAULT_SETTINGS = Path("config/settings.toml")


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
        settings_for_import = import_settings(settings, config)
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

    results: list[tuple[str, str]] = []
    guard = SafetyGuard(target.pid)
    try:
        with guard:
            wait_for_focus(guard, target.pid)
            guard.check_focus()
            # Prints each unexpected window as found, since a popup may be gone by
            # the time a person looks.
            check_popups = popup_check(
                guard,
                target.pid,
                settings.get("rpa", {}).get("expected_windows", []),
                screenshots / "demo_import_popup.png",
                import_titles=ui.titles,
            )

            try:
                imported = import_lines(
                    guard,
                    import_actions(ui),
                    xlsx,
                    expected_rows,
                    settings_for_import,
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
        return 4

    return print_results("import", 22, results)


if __name__ == "__main__":
    raise SystemExit(main())
