"""Read-only startup self-check: confirm the header fields in
config/header_fields.toml still resolve to exactly one control each (issue #26).

This never clicks or types (no `click_input`, `type_keys` or `set_edit_text`);
it only reads control names, types and positions. A missing or ambiguous field
means Candata changed since the config was written, and the run should stop
rather than type into the wrong place -- that is what this check is for.

Usage
-----
1. Open Candata and navigate to the screen to check. For `--screen cci`, open
   an EXISTING CCI first: this tool never clicks "Add" (that creates a new one).
2. Run:

       python tools/check_candata_fields.py --screen header
       python tools/check_candata_fields.py --screen cci

Exits 0 when every field for that screen resolved to exactly one control (or
is deferred); exits non-zero, with one line per failing field, otherwise.
Nothing a field read (a value) is ever printed or saved: only whether it
resolved, and the locator/relation used.
"""

import argparse
import sys
import time
import tomllib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.rpa.locate import ConfigError, PywinautoView, check_screen, load_config, walk
from src.rpa.safety import SafetyGuard, StopRun, WindowId
from tools.scan_candata_controls import enumerate_windows, pick_target, print_candidates

DEFAULT_CONFIG = Path("config/header_fields.toml")
DEFAULT_SETTINGS = Path("config/settings.toml")


def _read_toml(path: Path) -> dict:
    with path.open("rb") as fh:
        return tomllib.load(fh)


def _wait_for_focus(guard: SafetyGuard, target_pid: int, timeout: float = 10) -> None:
    """The console running this command has focus when it starts, not Candata.
    Poll instead of checking immediately, so there's time to click Candata up.
    Checks the stop signal every poll, same as SafetyGuard.wait_until, so Esc
    aborts this wait immediately instead of only once it ends."""
    guard.check()
    if guard._get_foreground_pid() == target_pid:
        return
    print(f"Click the Candata window to bring it to the front (waiting up to {timeout:g}s)...")
    deadline = time.perf_counter() + timeout
    while time.perf_counter() < deadline and guard._get_foreground_pid() != target_pid:
        guard.check()
        time.sleep(0.2)
    guard.check()


def _check_focus_and_popups(guard: SafetyGuard, target_pid: int) -> None:
    """One focus check, and one unknown-window check scoped to the target
    process (own always-present helper windows are allowed; new ones are not).
    """
    _wait_for_focus(guard, target_pid)
    guard.check_focus()

    def list_windows() -> list[WindowId]:
        return [
            WindowId(c.hwnd, c.title)
            for c in enumerate_windows()
            if c.pid == target_pid and not c.minimized
        ]

    # By hwnd, not title (issue #73): a later window that merely reuses one of
    # these titles is not mistaken for one of these already-open windows.
    baseline_hwnds = {w.hwnd for w in list_windows()}

    def is_expected(window: WindowId) -> bool:
        return window.hwnd in baseline_hwnds

    def screenshot(path: str) -> None:
        import pyautogui

        pyautogui.screenshot(path)

    out_dir = Path("output")
    out_dir.mkdir(exist_ok=True)
    guard.check_for_unknown_windows(
        is_expected,
        list_windows=list_windows,
        screenshot=screenshot,
        screenshot_path=str(out_dir / "check_candata_fields_popup.png"),
    )


def _inspect(root, label: str) -> None:
    """Print the control-tree neighborhood around every control named `label`:
    its type and position, its parent, and its parent's other children. Prints
    no values -- only names, control types and positions -- for debugging why
    a relation function did not find what it expected."""
    matches = [c for c in walk(root) if c.name == label]
    if not matches:
        print(f"No control named {label!r} found under the target window.")
        return
    for i, ctrl in enumerate(matches, 1):
        print(f"\nMatch {i}: control_type={ctrl.control_type!r} rect={ctrl.rectangle()}")
        parent = ctrl.parent()
        if parent is None:
            print("  (no parent)")
            continue
        print(
            f"  parent: control_type={parent.control_type!r} name={parent.name!r} "
            f"rect={parent.rectangle()}"
        )
        for sib in parent.children():
            marker = "  <-- this label" if sib is ctrl else ""
            print(
                f"    child: control_type={sib.control_type!r} name={sib.name!r} "
                f"rect={sib.rectangle()}{marker}"
            )


def parse_args(argv=None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument(
        "--screen", choices=("header", "cci"), default=None, help="which screen to check"
    )
    p.add_argument(
        "--inspect",
        metavar="LABEL",
        default=None,
        help="print the control-tree neighborhood around every control named LABEL "
        "(e.g. 'Weight'), instead of checking fields; prints no values",
    )
    p.add_argument("--config", type=Path, default=DEFAULT_CONFIG, help="path to header_fields.toml")
    p.add_argument("--settings", type=Path, default=DEFAULT_SETTINGS, help="path to settings.toml")
    p.add_argument(
        "--title",
        default=".",
        help="window title regex, case-insensitive (default: any -- Candata's title is "
        "the customer/shipment name, not the word 'candata')",
    )
    p.add_argument("--process", default="candata", help="process exe name regex (default: candata)")
    p.add_argument(
        "--handle",
        default=None,
        type=lambda s: int(s, 0),
        help="exact window handle (decimal or 0x hex)",
    )
    args = p.parse_args(argv)
    if not args.inspect and args.screen is None:
        p.error("--screen is required unless --inspect is given")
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
    except (OSError, tomllib.TOMLDecodeError, ConfigError) as exc:
        print(f"Could not read {args.config}: {exc}")
        return 1
    try:
        settings = _read_toml(args.settings)
    except (OSError, tomllib.TOMLDecodeError):
        settings = {}

    cands = enumerate_windows()
    target, others = pick_target(args, cands)
    if target is None:
        print(
            f"No window matched title /{args.title}/"
            + (f" and process /{args.process}/" if args.process else "")
            + ". Browsers, terminals and editors are excluded unless --process is given."
        )
        print_candidates(cands, "\nTop-level windows:")
        print("\nRerun with --title, --process or --handle.")
        return 2
    print(f"Target: {target.exe} (pid {target.pid})  hwnd={target.hwnd:#x}  {target.title}")
    if others:
        print_candidates(others, "Other matching windows (use --handle to pick one):")
    if target.minimized:
        print("The window is minimized. Restore it and rerun; this script does not touch windows.")
        return 3

    backend = config.get("meta", {}).get("backend", "uia")
    wait_seconds = settings.get("timeouts", {}).get("control_wait_seconds", 10)
    guard = SafetyGuard(target.pid)
    try:
        with guard:
            spec = pywinauto.Desktop(backend=backend).window(handle=target.hwnd)
            spec.wait("exists ready", timeout=wait_seconds)
            wrapper = spec.wrapper_object()
            _check_focus_and_popups(guard, target.pid)

            root = PywinautoView(wrapper)
            if args.inspect:
                _inspect(root, args.inspect)
                return 0
            results = check_screen(root, config, args.screen)
    except StopRun as exc:
        print(f"Stopped: {exc}")
        return 4
    except ConfigError as exc:
        print(str(exc))
        return 1

    for r in results:
        print(f"{r.field}: {r.status} ({r.detail})")

    failures = [r for r in results if r.status not in ("found", "skipped")]
    if failures:
        print(
            f"\n{len(failures)} field(s) did not resolve to exactly one control on the "
            f"{args.screen!r} screen; has Candata changed? Update {args.config}."
        )
        return 5
    print(f"\nAll fields on the {args.screen!r} screen resolved.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
