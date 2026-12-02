"""Shared scaffolding for the live dry-run demo scripts (issues #23, #24):
argument parsing, window picking, the focus wait, and the PASS/FAIL report.

Not a standalone tool: tools/demo_text_fields.py and
tools/demo_autocomplete_fields.py import from this, so a fix to any of it
(window picking, the focus-wait race, the report format) applies to both
instead of needing the same patch made twice.
"""

import argparse
import json
import time
import tomllib
from pathlib import Path

from src.rpa.safety import SafetyGuard
from tools.scan_candata_controls import Candidate, enumerate_windows, pick_target, print_candidates

DEFAULT_CONFIG = Path("config/header_fields.toml")
DEFAULT_SETTINGS = Path("config/settings.toml")
DEFAULT_SHIPMENT = Path("tests/fixtures/example_shipment.json")


def read_toml(path: Path) -> dict:
    with path.open("rb") as fh:
        return tomllib.load(fh)


def read_shipment(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def wait_for_focus(guard: SafetyGuard, target_pid: int, timeout: float = 10) -> None:
    """Poll for Candata to come to the front: the console running this
    command has focus when it starts, not Candata. Checks the stop signal
    every poll (same as SafetyGuard.wait_until), so Esc aborts this wait
    immediately instead of only once it ends."""
    guard.check()
    if guard._get_foreground_pid() == target_pid:
        return
    print(f"Click the Candata window to bring it to the front (waiting up to {timeout:g}s)...")
    deadline = time.perf_counter() + timeout
    while time.perf_counter() < deadline and guard._get_foreground_pid() != target_pid:
        guard.check()
        time.sleep(0.2)
    guard.check()


def add_common_args(p: argparse.ArgumentParser) -> None:
    """--screen, --config, --settings, --shipment, --title, --process,
    --handle -- the arguments every dry-run script takes."""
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


def find_target(args: argparse.Namespace) -> tuple[Candidate | None, int]:
    """`pick_target` plus the usual not-found/minimized messages.

    Returns `(target, exit_code)`: `exit_code` is 0 when `target` is usable;
    otherwise `target` is `None` and `exit_code` (2: not found, 3: minimized)
    is what `main()` should return.
    """
    cands = enumerate_windows()
    target, others = pick_target(args, cands)
    if target is None:
        print(
            f"No window matched title /{args.title}/"
            + (f" and process /{args.process}/" if args.process else "")
        )
        print_candidates(cands, "\nTop-level windows:")
        return None, 2
    print(f"Target: {target.exe} (pid {target.pid})  hwnd={target.hwnd:#x}  {target.title}")
    if others:
        print_candidates(others, "Other matching windows (use --handle to pick one):")
    if target.minimized:
        print("The window is minimized. Restore it and rerun; this script does not touch windows.")
        return None, 3
    return target, 0


def print_results(screen: str, issue: int, results: list[tuple[str, str]]) -> int:
    """Print the PASS/FAIL/SKIP summary and the save reminder; returns the
    exit code `main()` should return (0 if nothing failed, else 5)."""
    print(f"\n=== Dry run results for {screen!r} (copy into issue #{issue}) ===")
    for name, status in results:
        print(f"- {name}: {status}")
    print("\nClose this entry WITHOUT SAVING.")
    return 0 if all(not status.startswith("FAIL") for _, status in results) else 5
