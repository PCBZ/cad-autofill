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
import sys
import tomllib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.rpa.locate import ConfigError, PywinautoView, load_config
from src.rpa.safety import SafetyGuard, StopRun
from src.rpa.text_fields import FieldActions, FillError, fill_text_field
from tools.dry_run_common import (
    add_common_args,
    find_target,
    print_results,
    read_shipment,
    read_toml,
    wait_for_focus,
)

# Which fields this dry run tries, per screen -- the issue #23 scope (text,
# integer, decimal fields only; party/autocomplete fields are #24, eta and
# vessel_voyage are undecided).
FIELDS_BY_SCREEN = {
    "header": ["bl_number", "cargo_control_number", "container", "gross_weight"],
    "cci": ["packages"],
}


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


def parse_args(argv=None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    add_common_args(p)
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
        settings = read_toml(args.settings)
    except (OSError, tomllib.TOMLDecodeError):
        settings = {}
    try:
        shipment = read_shipment(args.shipment)
    except (OSError, ValueError) as exc:
        print(f"Could not read {args.shipment}: {exc}")
        return 1

    target, code = find_target(args)
    if target is None:
        return code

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
            wait_for_focus(guard, target.pid)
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
                    # A fill failure is a stop, not "try the next field": later
                    # fields are reported skipped, not attempted.
                    results.append((name, f"FAIL: {exc}"))
                    remaining = field_names[field_names.index(name) + 1 :]
                    results.extend((n, "SKIP: a previous field failed") for n in remaining)
                    break
    except StopRun as exc:
        print(f"Stopped: {exc}")
        return 4

    return print_results(args.screen, 23, results)


if __name__ == "__main__":
    raise SystemExit(main())
