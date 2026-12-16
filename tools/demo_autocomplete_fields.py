"""Dry run src.rpa.autocomplete_fields against Candata (issue #24).

UNVERIFIED: how Candata's candidate list is represented in the UI Automation
tree is not yet known (a "List" control near the field, a separate popup
window, something else). `find_candidate_list` in src/rpa/windows.py is a
best-effort guess -- it tries a UIA List control near the typed field first,
then scans the process's other top-level windows for one -- expect to revise
it after seeing what actually appears, the same way src/rpa/locate.py's relations
needed fixing after inspecting real Candata.

Fills carrier_code, port_of_entry (header) and package_type, currency (cci)
with the values in tests/fixtures/example_shipment.json: package_type ("CT")
and currency ("USD") are real Candata reference codes (not shipment data),
chosen because an autocomplete field must match an existing candidate;
carrier_code/port_of_entry have no confirmed valid code yet, so they are left
out of the fixture and will be reported "SKIP" (an empty value), not tested.

Every field also needs `status = "verified"` in config/header_fields.toml
(fill_autocomplete_field refuses anything else); that is already the case
for these four as of issue #26/PR #57.

Usage
-----
1. Open Candata, a NEW entry, on the header screen. Never save it.
   Run:
       python tools/demo_autocomplete_fields.py --screen header
2. Open an EXISTING CCI (never "Add"). Run:
       python tools/demo_autocomplete_fields.py --screen cci
3. Close the entry without saving.
"""

import argparse
import sys
import tomllib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.rpa.autocomplete_fields import FillError, fill_autocomplete_field
from src.rpa.locate import ConfigError, PywinautoView, load_config
from src.rpa.safety import SafetyGuard, StopRun
from src.rpa.windows import autocomplete_actions
from tools.dry_run_common import (
    add_common_args,
    find_target,
    print_results,
    read_shipment,
    read_toml,
    wait_for_focus,
)

# Which fields this dry run tries, per screen -- the issue #24 scope.
FIELDS_BY_SCREEN = {
    "header": ["carrier_code", "port_of_entry"],
    "cci": ["package_type", "currency"],
}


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
    # Reused for both the control wait and the candidate-list wait: settings.toml
    # has no dedicated key for the latter, and the two are similar in kind (both
    # "how long Candata may take to respond").
    wait_seconds = settings.get("timeouts", {}).get("control_wait_seconds", 10)
    field_names = FIELDS_BY_SCREEN[args.screen]
    values = shipment.get(args.screen, {})
    actions = autocomplete_actions(backend, target.pid)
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
                    status = fill_autocomplete_field(
                        name,
                        config[name],
                        values.get(name),
                        root,
                        guard,
                        actions,
                        candidate_wait_seconds=wait_seconds,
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

    return print_results(args.screen, 24, results)


if __name__ == "__main__":
    raise SystemExit(main())
