"""Dry run src.rpa.text_fields against Candata with a made-up shipment (issue #23).

Fills only the fields config/header_fields.toml marks `status = "verified"` and
a text/integer/decimal `type`, using the fake values in
tests/fixtures/example_shipment.json (EXAMPLE0000001-style; never real shipment
data). Reads each field back and reports PASS/FAIL per field, exactly as
src.rpa.text_fields.fill_text_field verifies it. The screen is left as-is
afterward: close the entry WITHOUT SAVING when you are done.

This does not set `[meta] automation_enabled`; it calls `fill_text_field`
directly with the fields it means to try, not `fill_header_fields`'s
all-or-nothing gate, so it works before that flag is ever turned on.

Every field still needs `status = "verified"` in config/header_fields.toml,
though (fill_text_field refuses anything else): nothing in this repo sets
that automatically, including the read-only tools/check_candata_fields.py --
it has to be set by hand, or already be set (see issue #26/PR #57). Expect
every field to report "FAIL: status is not 'verified'" until it is.

Usage
-----
1. Open Candata, a NEW entry, on the header screen. Never save it.
   Run:
       python tools/demo_text_fields.py --screen header
2. Open an EXISTING CCI (never "Add"). Run:
       python tools/demo_text_fields.py --screen cci
3. Close the entry without saving.
"""

import argparse
import json
import sys
import time
import tomllib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.rpa.locate import ConfigError, PywinautoView, load_config
from src.rpa.safety import SafetyGuard, StopRun
from src.rpa.text_fields import FieldActions, FillError, fill_text_field
from tools.scan_candata_controls import enumerate_windows, pick_target, print_candidates

DEFAULT_CONFIG = Path("config/header_fields.toml")
DEFAULT_SETTINGS = Path("config/settings.toml")
DEFAULT_SHIPMENT = Path("tests/fixtures/example_shipment.json")

# Which fields this dry run tries, per screen -- the issue #23 scope (text,
# integer, decimal fields only; party/autocomplete fields are #24, eta and
# vessel_voyage are undecided).
FIELDS_BY_SCREEN = {
    "header": ["bl_number", "cargo_control_number", "container", "gross_weight"],
    "cci": ["packages"],
}


def _read_toml(path: Path) -> dict:
    with path.open("rb") as fh:
        return tomllib.load(fh)


def _pywinauto_actions() -> FieldActions:
    def click_input(view: PywinautoView) -> None:
        view._ctrl.click_input()

    def select_all(view: PywinautoView) -> None:
        view._ctrl.type_keys("^a")

    def type_keys(view: PywinautoView, chunk: str) -> None:
        view._ctrl.type_keys(chunk, with_spaces=True)

    def read_value(view: PywinautoView) -> str:
        try:
            return str(view._ctrl.get_value())
        except Exception:
            return view._ctrl.window_text()

    return FieldActions(
        click_input=click_input, select_all=select_all, type_keys=type_keys, read_value=read_value
    )


def _wait_for_focus(guard: SafetyGuard, target_pid: int, timeout: float = 10) -> None:
    guard.check()
    if guard._get_foreground_pid() == target_pid:
        return
    print(f"Click the Candata window to bring it to the front (waiting up to {timeout:g}s)...")
    deadline = time.perf_counter() + timeout
    while time.perf_counter() < deadline and guard._get_foreground_pid() != target_pid:
        guard.check()
        time.sleep(0.2)
    guard.check()


def parse_args(argv=None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument(
        "--screen", required=True, choices=("header", "cci"), help="which screen to dry-run"
    )
    p.add_argument("--config", type=Path, default=DEFAULT_CONFIG, help="path to header_fields.toml")
    p.add_argument("--settings", type=Path, default=DEFAULT_SETTINGS, help="path to settings.toml")
    p.add_argument(
        "--shipment", type=Path, default=DEFAULT_SHIPMENT, help="path to the fake shipment JSON"
    )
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
        return 1
    try:
        settings = _read_toml(args.settings)
    except (OSError, tomllib.TOMLDecodeError):
        settings = {}
    try:
        shipment = json.loads(args.shipment.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"Could not read {args.shipment}: {exc}")
        return 1

    cands = enumerate_windows()
    target, others = pick_target(args, cands)
    if target is None:
        print(
            f"No window matched title /{args.title}/"
            + (f" and process /{args.process}/" if args.process else "")
        )
        print_candidates(cands, "\nTop-level windows:")
        return 2
    print(f"Target: {target.exe} (pid {target.pid})  hwnd={target.hwnd:#x}  {target.title}")
    if others:
        print_candidates(others, "Other matching windows (use --handle to pick one):")
    if target.minimized:
        print("The window is minimized. Restore it and rerun; this script does not touch windows.")
        return 3

    backend = config.get("meta", {}).get("backend", "uia")
    wait_seconds = settings.get("timeouts", {}).get("control_wait_seconds", 10)
    field_names = FIELDS_BY_SCREEN[args.screen]
    values = shipment.get(args.screen, {})
    actions = _pywinauto_actions()
    results: list[tuple[str, str]] = []

    guard = SafetyGuard(target.pid)
    try:
        with guard:
            spec = pywinauto.Desktop(backend=backend).window(handle=target.hwnd)
            spec.wait("exists ready", timeout=wait_seconds)
            wrapper = spec.wrapper_object()
            _wait_for_focus(guard, target.pid)
            guard.check_focus()
            root = PywinautoView(wrapper)

            for name in field_names:
                if name not in config:
                    results.append((name, "SKIP: not in config"))
                    continue
                try:
                    status = fill_text_field(
                        name,
                        config[name],
                        values.get(name),
                        root,
                        guard,
                        actions,
                        wait_seconds=wait_seconds,
                    )
                    results.append((name, status.upper()))
                except FillError as exc:
                    results.append((name, f"FAIL: {exc}"))
    except StopRun as exc:
        print(f"Stopped: {exc}")
        return 4

    print(f"\n=== Dry run results for {args.screen!r} (copy into issue #23) ===")
    for name, status in results:
        print(f"- {name}: {status}")
    print("\nClose this entry WITHOUT SAVING.")
    return 0 if all(not status.startswith("FAIL") for _, status in results) else 5


if __name__ == "__main__":
    raise SystemExit(main())
