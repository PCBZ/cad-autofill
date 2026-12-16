"""cad-autofill command line.

    python main.py fetch                      Gmail label -> inbox/<shipment>/
    python main.py extract inbox/<shipment>   PDFs -> shipment JSON, validation report, import xlsx
    python main.py fill inbox/<shipment>      Candata: fill header, import lines, stop before submit

`extract` resumes by itself after a validation failure: once every entry in
output/<shipment>/corrections.toml is filled in, running it again applies the
corrections and validates without calling the extraction crew. A shipment whose
PDFs, prompts and model are unchanged reuses its saved extraction (no model call);
`extract --fresh` calls the model again. Neither applies once a shipment is in
review (a corrections.toml or saved review entries): to start it over, delete
output/<shipment>/.

`fill` needs extract's output in output/<shipment>/ (copied over if extract ran on
another computer). It asks a person to open each Candata screen in turn, fills the
header fields that have a filler, imports the invoice lines, and writes
output/<shipment>/fill_log.md with the fields to type by hand. It never saves or
submits.

Exit codes: 0 done, 1 settings error (settings.toml,
excel_template.toml, header_fields.toml, import_controls.toml, the key, the Gmail
OAuth client or token; fill also: automation not turned on yet, or not on Windows),
2 bad arguments, 3 not implemented yet,
4 stopped for a person (a scanned PDF, validation issues to correct, an output file
that could not be written, such as an xlsx open in Excel; fill: no finished extract
output, Candata not found, another fill running, or the run stopped early),
5 Gmail refused a request, the sign-in failed, or the label does not exist.

Settings are always read from config/settings.toml, except that fetch's GMAIL_MAILBOX,
GMAIL_LABEL and GMAIL_ALLOWED_SENDERS in .env (if set) override the matching [gmail]
setting (see .env.example). Only the standard library is imported at module level, so
`fill` runs on the Candata computer with requirements-fill.txt alone (no CrewAI, no
dotenv).
"""

import sys

if sys.version_info < (3, 11):
    sys.exit("cad-autofill needs Python 3.11 or newer (config files are read with tomllib).")

import argparse
import os
import tomllib
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent
SETTINGS_FILE = PROJECT_ROOT / "config" / "settings.toml"

# CrewAI telemetry, tracing and the update check stay off whatever .env says: traces can
# contain shipment text, and the update check is a request to pypi.org on every run.
# Set before anything imports crewai (tools/check_crewai_offline.py verifies this).
CREWAI_OFF = {
    "CREWAI_DISABLE_TELEMETRY": "true",
    "CREWAI_TRACING_ENABLED": "false",
    "CREWAI_DISABLE_VERSION_CHECK": "true",
}


def apply_switches() -> None:
    os.environ.update(CREWAI_OFF)
    # Our own run trace (src/telemetry.py) uses the OpenTelemetry SDK, which does nothing
    # at all when OTEL_SDK_DISABLED=true. CrewAI is kept quiet by the switches above.
    os.environ.pop("OTEL_SDK_DISABLED", None)


apply_switches()

EXIT_SETTINGS = 1  # settings.toml missing or invalid, or the model key missing (argparse uses 2 for bad arguments)
EXIT_NOT_IMPLEMENTED = 3
EXIT_NEEDS_PERSON = 4  # stopped on purpose: scanned PDF, open issues, unwritable xlsx
EXIT_GMAIL = 5  # fetch: Gmail refused a request, the sign-in failed, or the label is missing


def load_env() -> None:
    """Load .env: the OpenRouter key for extract, and optionally GMAIL_MAILBOX/GMAIL_LABEL/
    GMAIL_ALLOWED_SENDERS for fetch (a real mailbox, label or sender list can be personal or
    customer-specific; .env is gitignored, config/settings.toml is not). fetch's OAuth client
    and token are in secrets/ regardless."""
    from dotenv import load_dotenv  # requirements-extract.txt

    load_dotenv(PROJECT_ROOT / ".env", override=False)
    apply_switches()


def load_settings() -> dict:
    with SETTINGS_FILE.open("rb") as f:
        return tomllib.load(f)


def not_implemented(message: str) -> int:
    print(message, file=sys.stderr)
    return EXIT_NOT_IMPLEMENTED


def fetch(settings: dict) -> int:
    load_env()
    from src.gmail_reader import FetchSettingsError, GmailError, run_fetch

    try:
        result = run_fetch(settings, PROJECT_ROOT)
    except FetchSettingsError as e:
        print(e, file=sys.stderr)
        return EXIT_SETTINGS
    except GmailError as e:
        print(e, file=sys.stderr)
        return EXIT_GMAIL
    for message in result.messages:
        print(message)
    return 0


def extract(settings: dict, shipment: Path, *, fresh: bool = False) -> int:
    load_env()
    # These import CrewAI, which fill does not need.
    from src import openrouter
    from src.classifier.hs_check import check_hs_settings, make_hs_checker, uses_hs_check
    from src.crews.extraction.crew import (
        check_document_settings,
        make_extractor,
        make_fingerprint,
        uses_jev,
    )

    try:
        check_document_settings(settings)
        check_hs_settings(settings)
    except ValueError as e:
        print(f"settings.toml: {e}", file=sys.stderr)
        return EXIT_SETTINGS
    model = settings["models"]["extraction"]
    needs_key = openrouter.uses_openrouter(model) or uses_jev(settings) or uses_hs_check(settings)
    if needs_key and not openrouter.api_key(settings):
        name = openrouter.api_key_env(settings)
        print(f"{name} is not set (put it in .env; see README).", file=sys.stderr)
        return EXIT_SETTINGS
    from src.excel_writer import TemplateError
    from src.flow import OUTCOME_DONE, run_extract

    output_dir = PROJECT_ROOT / settings["paths"]["output"] / shipment.name
    try:
        state = run_extract(
            settings,
            shipment,
            output_dir,
            extractor=make_extractor(settings),
            fingerprint=make_fingerprint(settings),
            fresh=fresh,
            hs_checker=make_hs_checker(settings, PROJECT_ROOT),
        )
    except NotImplementedError as e:
        return not_implemented(str(e))
    except TemplateError as e:
        print(e, file=sys.stderr)
        return EXIT_SETTINGS
    for message in state.messages:
        print(message)
    from src.review import waiting_for_review

    others = [n for n in waiting_for_review(output_dir.parent) if n != shipment.name]
    if others:
        print("other shipments waiting for review: " + ", ".join(others))
    return 0 if state.outcome == OUTCOME_DONE else EXIT_NEEDS_PERSON


FIELD_CONFIG = PROJECT_ROOT / "config" / "header_fields.toml"
IMPORT_CONFIG = PROJECT_ROOT / "config" / "import_controls.toml"


def fill(settings: dict, shipment: Path) -> int:
    """Everything is checked before Candata is touched: the configs, extract's output,
    and that this run is allowed (src/fill.py `check_ready`). Then a person opens each
    screen when asked, and the run stops before submission."""
    import datetime as dt

    from src import fill as filler
    from src.rpa.locate import ConfigError, load_config
    from src.rpa.windows import import_settings

    output_dir = PROJECT_ROOT / settings["paths"]["output"] / shipment.name
    try:
        field_config = load_config(FIELD_CONFIG)
        import_config = load_config(IMPORT_CONFIG)
        import_settings(settings, import_config)
    except (OSError, tomllib.TOMLDecodeError, ConfigError) as e:
        print(e, file=sys.stderr)
        return EXIT_SETTINGS
    try:
        loaded, xlsx_sha256 = filler.load_shipment(output_dir)
    except filler.FillInputError as e:
        print(e, file=sys.stderr)
        return EXIT_NEEDS_PERSON
    try:
        plan = filler.plan_fields(loaded, field_config)
        filler.check_ready(field_config, import_config, plan)
    except filler.FillSettingsError as e:
        print(e, file=sys.stderr)
        return EXIT_SETTINGS
    if sys.platform != "win32":
        print("fill runs on the Windows computer with Candata.", file=sys.stderr)
        return EXIT_SETTINGS

    from src.rpa import windows
    from src.rpa.safety import AlreadyRunning, acquire_single_instance_lock

    try:
        # Held until this process exits; Windows releases it then, even after a crash.
        acquire_single_instance_lock(settings["rpa"]["single_instance_lock_name"])
        guard, steps = windows.connect(settings, import_config, output_dir)
    except ImportError as e:
        print(f"{e}: install requirements-fill.txt (see README)", file=sys.stderr)
        return EXIT_SETTINGS
    except (AlreadyRunning, windows.CandataNotFound) as e:
        print(e, file=sys.stderr)
        return EXIT_NEEDS_PERSON
    started = dt.datetime.now()

    def log_text(result: "filler.FillResult") -> str:
        return filler.fill_log(shipment.name, loaded, plan, result, started)

    with guard:
        # The log is rewritten as the run goes, so an interrupted run reads as unfinished.
        result = filler.run_fill(
            loaded,
            field_config,
            output_dir / filler.XLSX_FILE,
            xlsx_sha256,
            guard,
            steps,
            progress=lambda so_far: filler.write_fill_log(output_dir, log_text(so_far)),
        )
    print(f"stopped: {result.stopped}" if result.stopped else "done: stopped before submission")
    manual = [f.name for f in plan if result.fields.get(f.name) == filler.TYPE_BY_HAND]
    if manual:
        print("type by hand: " + ", ".join(manual))
    try:
        log = filler.write_fill_log(output_dir, log_text(result))
    except OSError as e:
        # Never lose the report of what was done to Candata.
        print(f"could not write {output_dir / filler.FILL_LOG} ({e}); the log:", file=sys.stderr)
        print(log_text(result), file=sys.stderr)
        return EXIT_NEEDS_PERSON
    print(f"Candata was not saved or submitted; see {log}")
    return EXIT_NEEDS_PERSON if result.stopped else 0


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="main.py",
        description="Fill Candata CAD entries from shipment documents. Always stops before submission.",
    )
    sub = parser.add_subparsers(dest="command", required=True, metavar="command")
    sub.add_parser("fetch", help="fetch new shipment emails from Gmail into inbox/")
    for name, help_text in [
        ("extract", "extract one shipment (resumes after a filled-in corrections.toml)"),
        ("fill", "fill Candata and import the lines, stop before submit (Candata computer)"),
    ]:
        command = sub.add_parser(name, help=help_text)
        command.add_argument(
            "shipment",
            type=Path,
            help="shipment folder, e.g. inbox/<shipment> (fill reads output/<shipment>/)",
        )
        if name == "extract":
            command.add_argument(
                "--fresh",
                action="store_true",
                help="call the model again even if the PDFs, prompts and model are unchanged "
                "(not once the shipment is in review: delete output/<shipment>/ to start over)",
            )
    args = parser.parse_args(argv)
    # fill only needs the shipment's name: the Candata computer may have output/<shipment>/
    # copied over without the inbox folder.
    if args.command == "extract" and not args.shipment.is_dir():
        parser.error(f"not a folder: {args.shipment}")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        settings = load_settings()
    except FileNotFoundError:
        print(f"settings file not found: {SETTINGS_FILE}", file=sys.stderr)
        return EXIT_SETTINGS
    except tomllib.TOMLDecodeError as e:
        print(f"settings file is not valid TOML: {SETTINGS_FILE}: {e}", file=sys.stderr)
        return EXIT_SETTINGS
    if args.command == "fetch":
        return fetch(settings)
    if args.command == "extract":
        return extract(settings, args.shipment, fresh=args.fresh)
    return fill(settings, args.shipment)


if __name__ == "__main__":
    sys.exit(main())
