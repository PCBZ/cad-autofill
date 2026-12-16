"""Offline tests for src/fill.py and `main.py fill`: a fake Candata (controls, UI
actions, the person's answers), no pywinauto, no real clicks or keys."""

import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pydantic import ValidationError

from src import fill, handoff
from src.fill import (
    EMPTY,
    FAILED,
    FILLED,
    NOT_REACHED,
    TYPE_BY_HAND,
    FillInputError,
    FillSettingsError,
    Steps,
    check_ready,
    fill_log,
    load_shipment,
    plan_fields,
    run_fill,
)
from src.rpa.autocomplete_fields import AutocompleteActions
from src.rpa.importer import ImporterError
from src.rpa.safety import SafetyGuard, StopRun
from src.rpa.text_fields import FieldActions
from src.schema import Shipment


def edit(title, screen, kind, **extra):
    return {
        "strategy": "tier1",
        "status": "verified",
        "screen": screen,
        "type": kind,
        "locator": {"title": title, "control_type": "Edit"},
        **extra,
    }


FIELD_CONFIG = {
    "meta": {"schema_version": 1, "automation_enabled": True},
    "bl_number": edit("Bill of Lading", "header", "text"),
    "carrier_code": edit("Carrier", "header", "autocomplete"),
    "eta": edit("ETA Date", "header", "datetime"),
    "gross_weight": edit("Weight", "header", "decimal"),
    "port_of_loading": {"strategy": "deferred", "status": "not_needed", "type": "autocomplete"},
    "packages": edit("Count", "cci", "integer"),
    "currency": edit("Currency", "cci", "autocomplete"),
    "shipper": edit("Shipper", "cci", "party"),
}
IMPORT_CONFIG = {"meta": {"schema_version": 1, "status": "confirmed", "column_mapping": []}}


def shipment_data(**header):
    values = {
        "bl_number": "EXAMPLE0000001",
        "carrier_code": "EXMP",
        "eta": "2026-12-20",
        "packages": 20,
        "currency": "USD",
        "shipper": "Example Shipper | Co",
        **header,
    }
    line = {
        "line_no": 1,
        "description": "Example goods",
        "hs_code": "8406.90.00.00",
        "country_of_origin": "CN",
        "quantity": 2,
        "unit": "PCS",
        "unit_price": 1.25,
        "amount": 2.5,
    }
    return {
        "header": {
            name: {"value": value, "source": "bl"}
            for name, value in values.items()
            if value is not None
        },
        "lines": [line, {**line, "line_no": 2, "amount": 0.75}],
        "validation": {"passed": True, "issues": []},
    }


def shipment(**header) -> Shipment:
    return Shipment.model_validate(shipment_data(**header))


class FakeCtrl:
    def __init__(self, name="", control_type="", children=()):
        self.name = name
        self.control_type = control_type
        self._children = list(children)
        self._parent = None
        for child in self._children:
            child._parent = self

    def children(self):
        return list(self._children)

    def parent(self):
        return self._parent

    def rectangle(self):
        return None


class FakeCandata:
    """One window holding every field's Edit (each stage sees the same tree). Typing
    sets a box's text; an autocomplete box lists its typed text as the one candidate."""

    def __init__(self, *, titles=None, start=None, typed_raises=None):
        titles = titles or [spec["locator"]["title"] for spec in fill_specs()]
        self.root = FakeCtrl("Candata", "Window", [FakeCtrl(t, "Edit") for t in titles])
        self.text = dict(start or {})
        self.typed: list[str] = []
        self.typed_raises = typed_raises

    def _type(self, view, chunk):
        if self.typed_raises:
            raise self.typed_raises
        self.text[view.name] = self.text.get(view.name, "") + chunk
        self.typed.append(view.name)

    def text_actions(self, name):
        return FieldActions(
            click_input=lambda v: None,
            select_all=lambda v: self.text.__setitem__(v.name, ""),
            type_keys=self._type,
            read_value=lambda v: self.text.get(v.name, ""),
        )

    def autocomplete_actions(self, name):
        text = self.text_actions(name)
        return AutocompleteActions(
            click_input=text.click_input,
            select_all=text.select_all,
            type_keys=text.type_keys,
            read_value=text.read_value,
            list_candidates=lambda v: [FakeCtrl(self.text.get(v.name, ""), "ListItem")],
            select_candidate=lambda c: None,
        )


def fill_specs():
    return [s for n, s in FIELD_CONFIG.items() if n != "meta" and "locator" in s]


def guard() -> SafetyGuard:
    return SafetyGuard(
        1, register=lambda *a: None, unregister=lambda h: None, get_foreground_pid=lambda: 1
    )


class Run:
    """run_fill against a FakeCandata, with the person's answers, a popup check and an
    import result. `after_ok` raises `imported` (an exception) after calling on_ok."""

    def __init__(
        self, candata=None, *, answers=None, imported=2, bring=None, popups=None, after_ok=False
    ):
        self.candata = candata or FakeCandata()
        self.answers = iter(answers or ["go", "go", "go"])
        self.said: list[str] = []
        self.imports: list[tuple] = []
        self.imported = imported
        self.after_ok = after_ok
        self.guard = guard()
        self.bring = bring
        self.popups = popups
        self.popup_stages: list[str] = []
        self.popup_checks = 0
        self.progress: list[fill.FillResult] = []
        self._tmp = tempfile.TemporaryDirectory()
        self.xlsx = Path(self._tmp.name) / fill.XLSX_FILE
        self.xlsx.write_bytes(b"xlsx")
        self.xlsx_sha256 = handoff.sha256(self.xlsx)

    def import_lines(self, xlsx, rows, total, on_ok):
        self.imports.append((xlsx, rows, total))
        if isinstance(self.imported, Exception):
            if self.after_ok:
                on_ok()
            raise self.imported
        on_ok()
        return self.imported

    def popup_check(self, stage):
        self.popup_stages.append(stage)

        def check():
            self.popup_checks += 1
            if self.popups:
                self.popups(stage, self.popup_checks)

        return check

    def bring_to_front(self):
        if self.bring:
            self.bring(self.guard)
        return self.candata.root

    def __call__(self, ship=None, config=FIELD_CONFIG, progress=None):
        steps = Steps(
            say=self.said.append,
            confirm=lambda prompt: next(self.answers),
            bring_to_front=self.bring_to_front,
            popup_check=self.popup_check,
            text_actions=self.candata.text_actions,
            autocomplete_actions=self.candata.autocomplete_actions,
            import_lines=self.import_lines,
            wait_seconds=0.01,
        )
        return run_fill(
            ship or shipment(),
            config,
            self.xlsx,
            self.xlsx_sha256,
            self.guard,
            steps,
            progress=progress
            or (lambda result: self.progress.append(result.model_copy(deep=True))),
        )


class PlanTests(unittest.TestCase):
    def test_each_field_gets_its_filler_and_value(self):
        plan = {f.name: f for f in plan_fields(shipment(), FIELD_CONFIG)}
        self.assertEqual(plan["bl_number"].how, fill.TEXT)
        self.assertEqual(plan["gross_weight"].how, fill.TEXT)
        self.assertEqual(plan["carrier_code"].how, fill.AUTOCOMPLETE)
        self.assertEqual(plan["eta"].how, fill.MANUAL)
        self.assertEqual(plan["shipper"].how, fill.MANUAL)
        self.assertEqual(plan["packages"].value, 20)
        self.assertIsNone(plan["gross_weight"].value)  # not extracted
        self.assertNotIn("port_of_loading", plan)  # deferred

    def test_an_empty_string_counts_as_nothing_extracted(self):
        plan = {f.name: f for f in plan_fields(shipment(bl_number=""), FIELD_CONFIG)}
        self.assertIsNone(plan["bl_number"].value)


class CheckReadyTests(unittest.TestCase):
    def config(self, **changes):
        config = {name: dict(spec) for name, spec in FIELD_CONFIG.items()}
        for name, spec in changes.items():
            config[name].update(spec)
        return config

    def check(self, config, import_config=IMPORT_CONFIG, ship=None):
        check_ready(config, import_config, plan_fields(ship or shipment(), config))

    def test_a_ready_config_passes(self):
        self.check(FIELD_CONFIG)

    def test_automation_must_be_turned_on(self):
        with self.assertRaisesRegex(FillSettingsError, "automation_enabled"):
            self.check(self.config(meta={"automation_enabled": False}))

    def test_a_field_to_type_must_be_verified(self):
        with self.assertRaisesRegex(FillSettingsError, "currency"):
            self.check(self.config(currency={"status": "draft"}))

    def test_an_unverified_field_with_nothing_to_type_is_no_obstacle(self):
        self.check(self.config(currency={"status": "draft"}), ship=shipment(currency=None))

    def test_an_unverified_field_typed_by_hand_is_no_obstacle(self):
        self.check(self.config(shipper={"status": "draft"}))

    def test_an_unknown_screen_is_refused(self):
        with self.assertRaisesRegex(FillSettingsError, "packages has screen 'parties'"):
            self.check(self.config(packages={"screen": "parties"}))

    def test_the_import_controls_must_be_confirmed(self):
        with self.assertRaisesRegex(FillSettingsError, "import_controls"):
            self.check(FIELD_CONFIG, {"meta": {"status": "draft"}})


class LoadShipmentTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def write(self, data=None, *, xlsx=True, manifest=True):
        path = self.dir / fill.SHIPMENT_FILE
        path.write_text(json.dumps(data or shipment_data()), encoding="utf-8")
        if xlsx:
            (self.dir / fill.XLSX_FILE).write_bytes(b"xlsx")
        if xlsx and manifest:
            handoff.write_manifest(self.dir)
        return path

    def test_a_finished_extract_loads(self):
        self.write()
        loaded, xlsx_sha256 = load_shipment(self.dir)
        self.assertEqual(len(loaded.lines), 2)
        self.assertEqual(xlsx_sha256, handoff.sha256(self.dir / fill.XLSX_FILE))

    def test_no_shipment_json(self):
        with self.assertRaisesRegex(FillInputError, "run `python main.py extract` first"):
            load_shipment(self.dir)

    def test_an_invalid_shipment_json(self):
        (self.dir / fill.SHIPMENT_FILE).write_text("{not json", encoding="utf-8")
        with self.assertRaisesRegex(FillInputError, "cannot read"):
            load_shipment(self.dir)

    def test_open_validation_issues(self):
        data = shipment_data()
        data["validation"] = {
            "passed": False,
            "issues": [{"field": "header.gross_weight", "issue": "differ"}],
        }
        self.write(data)
        with self.assertRaisesRegex(FillInputError, "open validation issues"):
            load_shipment(self.dir)

    def test_never_validated(self):
        data = shipment_data()
        del data["validation"]
        self.write(data)
        with self.assertRaisesRegex(FillInputError, "open validation issues"):
            load_shipment(self.dir)

    def test_no_invoice_lines(self):
        self.write({**shipment_data(), "lines": []})
        with self.assertRaisesRegex(FillInputError, "no invoice lines"):
            load_shipment(self.dir)

    def test_no_manifest(self):
        self.write(manifest=False)
        with self.assertRaisesRegex(FillInputError, "fill_manifest.json does not exist"):
            load_shipment(self.dir)

    def test_no_xlsx(self):
        self.write()
        (self.dir / fill.XLSX_FILE).unlink()
        with self.assertRaisesRegex(FillInputError, "invoice_lines.xlsx does not exist"):
            load_shipment(self.dir)

    def test_an_xlsx_from_another_extract_run(self):
        self.write()
        (self.dir / fill.XLSX_FILE).write_bytes(b"other lines")
        with self.assertRaisesRegex(FillInputError, "invoice_lines.xlsx does not match"):
            load_shipment(self.dir)

    def test_a_shipment_json_from_another_extract_run(self):
        self.write()
        data = shipment_data(bl_number="EXAMPLE0000009")
        (self.dir / fill.SHIPMENT_FILE).write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaisesRegex(FillInputError, "shipment.json does not match"):
            load_shipment(self.dir)

    def test_a_broken_manifest(self):
        self.write()
        for text in ("{not json", "[]", '{"format": 9, "files": {}}'):
            (self.dir / handoff.MANIFEST).write_text(text, encoding="utf-8")
            with self.assertRaises(FillInputError):
                load_shipment(self.dir)

    def test_the_xlsx_name_is_the_one_extract_writes(self):
        from src import excel_writer

        self.assertEqual(fill.XLSX_FILE, excel_writer.FILE_NAME)


class RunFillTests(unittest.TestCase):
    def test_fills_both_screens_then_imports(self):
        run = Run()
        result = run()
        self.assertIsNone(result.stopped)
        self.assertEqual(
            result.fields,
            {
                "bl_number": FILLED,
                "carrier_code": FILLED,
                "eta": TYPE_BY_HAND,
                "gross_weight": EMPTY,
                "packages": FILLED,
                "currency": FILLED,
                "shipper": TYPE_BY_HAND,
            },
        )
        self.assertEqual(run.candata.text["Bill of Lading"], "EXAMPLE0000001")
        self.assertEqual(run.candata.text["Count"], "20")
        self.assertEqual(run.candata.text["Currency"], "USD")
        self.assertNotIn("Shipper", run.candata.text)  # typed by hand
        self.assertNotIn("ETA Date", run.candata.text)
        self.assertEqual(run.imports, [(run.xlsx, 2, 3.25)])
        self.assertEqual(result.imported, 2)

    def test_asks_for_each_screen_with_the_warning(self):
        run = Run()
        run()
        screens = [m for m in run.said if m.strip().startswith("Next: open")]
        self.assertEqual(len(screens), 3)
        self.assertIn("header", screens[0])
        self.assertIn("CCI", screens[1])
        self.assertIn("Details tab", screens[2])
        self.assertEqual(sum("Do not touch the mouse" in m for m in run.said), 3)

    def test_a_field_that_cannot_be_filled_stops_the_run(self):
        # The B/L box already holds something else: never overwritten.
        run = Run(FakeCandata(start={"Bill of Lading": "OTHER"}))
        result = run()
        self.assertTrue(result.stopped.startswith("header: bl_number"))
        self.assertEqual(result.fields["bl_number"], FAILED)
        self.assertEqual(result.fields["carrier_code"], NOT_REACHED)
        self.assertEqual(result.fields["packages"], NOT_REACHED)
        self.assertEqual(result.fields["shipper"], TYPE_BY_HAND)
        self.assertEqual(run.imports, [])
        self.assertEqual(run.candata.text["Bill of Lading"], "OTHER")

    def test_no_go_for_the_next_screen_stops_there(self):
        run = Run(answers=["go", "no"])
        result = run()
        self.assertTrue(result.stopped.startswith("cci: "))
        self.assertEqual(result.fields["bl_number"], FILLED)
        self.assertEqual(result.fields["packages"], NOT_REACHED)
        self.assertEqual(run.imports, [])

    def test_a_failed_self_check_stops_before_any_field_on_that_screen(self):
        titles = [s["locator"]["title"] for s in fill_specs() if s["locator"]["title"] != "Shipper"]
        run = Run(FakeCandata(titles=titles))
        result = run()
        self.assertTrue(result.stopped.startswith("cci: Candata self-check failed"))
        self.assertEqual(result.fields["packages"], NOT_REACHED)  # not FAILED: never tried
        self.assertNotIn("Count", run.candata.text)

    def test_a_failed_import_is_a_stop(self):
        run = Run(imported=ImporterError("Import is greyed out"))
        result = run()
        self.assertEqual(result.stopped, "import: Import is greyed out")
        self.assertIsNone(result.imported)
        self.assertEqual(result.fields["currency"], FILLED)

    def test_esc_stops_the_run(self):
        run = Run(bring=lambda g: g.stop("'esc' was pressed"))
        result = run()
        self.assertEqual(result.stopped, "header: 'esc' was pressed")
        self.assertEqual(run.candata.typed, [])

    def test_an_unexpected_error_is_a_stop_too(self):
        run = Run(FakeCandata(typed_raises=OSError("COM error")))
        result = run()
        self.assertEqual(result.stopped, "header: unexpected error OSError: COM error")
        self.assertEqual(result.fields["bl_number"], FAILED)

    def test_an_empty_field_is_never_touched_so_its_status_does_not_matter(self):
        config = {name: dict(spec) for name, spec in FIELD_CONFIG.items()}
        config["currency"]["status"] = "draft"
        run = Run()
        result = run(shipment(currency=None), config)
        self.assertIsNone(result.stopped)
        self.assertEqual(result.fields["currency"], EMPTY)
        self.assertNotIn("Currency", run.candata.text)

    def test_each_stage_takes_its_own_popup_baseline(self):
        run = Run()
        run()
        self.assertEqual(run.popup_stages, ["header", "cci", "import"])

    def test_an_unexpected_window_mid_field_stops_the_run(self):
        def popups(stage, count):
            if stage == "cci":
                raise StopRun("unexpected window 'Error' (hwnd=0x9)")

        run = Run(popups=popups)
        result = run()
        self.assertEqual(result.stopped, "cci: unexpected window 'Error' (hwnd=0x9)")
        self.assertEqual(result.fields["bl_number"], FILLED)
        self.assertEqual(result.fields["packages"], NOT_REACHED)
        self.assertNotIn("Count", run.candata.text)

    def test_the_popup_check_runs_before_every_action_of_a_field(self):
        run = Run()
        run(shipment(carrier_code=None, packages=None, currency=None))
        # header and cci: one check when the stage starts, plus several per typed field
        # (only bl_number is typed); import: one.
        self.assertGreaterEqual(run.popup_checks, 2 + 5 + 1)

    def test_focus_lost_mid_type_stops_before_the_next_chunk(self):
        pids = iter([1] * 6 + [2] * 50)
        run = Run()
        run.guard._get_foreground_pid = lambda: next(pids)
        result = run(shipment(bl_number="EXAMPLE0000001EXAMPLE0000001"))
        self.assertIn("lost focus", result.stopped)
        self.assertEqual(result.fields["bl_number"], FAILED)
        self.assertLess(len(run.candata.text.get("Bill of Lading", "")), 28)

    def test_an_xlsx_changed_after_fill_started_is_not_imported(self):
        run = Run(bring=None)
        run.xlsx_sha256 = "0" * 64
        result = run()
        self.assertIn("import: ", result.stopped)
        self.assertIn("changed since fill started", result.stopped)
        self.assertEqual(run.imports, [])
        self.assertFalse(result.import_attempted)

    def test_a_check_failing_after_import_ok_is_remembered(self):
        run = Run(imported=ImporterError("Total Amount is 3.00"), after_ok=True)
        result = run()
        self.assertTrue(result.import_attempted)
        self.assertIsNone(result.imported)

    def test_progress_is_reported_before_the_first_stage_and_after_each_step(self):
        run = Run()
        result = run()
        self.assertTrue(
            all(f == NOT_REACHED or f == TYPE_BY_HAND for f in run.progress[0].fields.values())
        )
        self.assertFalse(any(p.finished for p in run.progress))
        self.assertEqual(run.progress[-1].imported, 2)
        self.assertTrue(result.finished)

    def test_a_log_that_cannot_be_written_stops_before_candata_is_touched(self):
        def progress(result):
            raise OSError("disk full")

        run = Run()
        result = run(progress=progress)
        self.assertEqual(result.stopped, ": unexpected error OSError: disk full")
        self.assertEqual(run.popup_stages, [])
        self.assertEqual(run.candata.typed, [])

    def test_a_typed_outcome_is_checked(self):
        with self.assertRaises(ValidationError):
            fill.FillResult(fields={"bl_number": "done"})
        with self.assertRaises(ValidationError):
            fill.PlannedField(name="x", screen="parties", how=fill.TEXT, value=None)


class FillLogTests(unittest.TestCase):
    NOW = dt.datetime(2026, 12, 14, 9, 30)

    def log(self, result):
        ship = shipment()
        return fill_log("20261214-abc", ship, plan_fields(ship, FIELD_CONFIG), result, self.NOW)

    def test_a_finished_run(self):
        text = self.log(Run()())
        self.assertIn("# Fill log: 20261214-abc", text)
        self.assertIn("Run 2026-12-14 09:30. Reached the end and stopped before submission.", text)
        self.assertIn("not saved and not submitted", text)
        self.assertIn("| bl_number | header | filled, read back |", text)
        self.assertIn("| gross_weight | header | nothing extracted: left blank |", text)
        self.assertIn("| shipper | cci | type by hand: `Example Shipper \\| Co` |", text)
        self.assertIn("Imported 2 of 2 lines", text)
        self.assertIn('Type the fields marked "type by hand"', text)

    def test_a_stopped_run(self):
        text = self.log(Run(FakeCandata(start={"Bill of Lading": "OTHER"}))())
        self.assertIn("Stopped early: header: bl_number", text)
        self.assertIn("| bl_number | header | **stopped here**: check this box |", text)
        self.assertIn("| packages | cci | not reached |", text)
        self.assertIn("Not imported (2 lines in invoice_lines.xlsx).", text)
        self.assertIn("close it without saving", text)

    def test_an_unfinished_run(self):
        result = fill.FillResult(fields={"bl_number": FILLED})
        text = self.log(result)
        self.assertIn("Not finished: fill is still running, or was interrupted", text)
        self.assertIn("| carrier_code | header | not reached |", text)
        self.assertIn("close it without saving", text)

    def test_an_import_whose_check_failed_after_ok(self):
        result = Run(imported=ImporterError("Total Amount"), after_ok=True)()
        text = self.log(result)
        self.assertIn("Import OK was clicked, but the result was not verified", text)
        self.assertIn("Do not import again", text)
        self.assertNotIn("Not imported", text)

    def test_a_manual_field_with_nothing_extracted(self):
        ship = shipment(eta=None)
        text = fill_log("s", ship, plan_fields(ship, FIELD_CONFIG), Run()(ship), self.NOW)
        self.assertIn("| eta | header | type by hand (nothing extracted) |", text)


class MainFillTests(unittest.TestCase):
    """main.fill's checks before Candata, and its Windows part with `connect` faked."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        config = self.root / "config"
        config.mkdir()
        self.field_config = config / "header_fields.toml"
        self.write_field_config(automation=True)
        self.import_config = config / "import_controls.toml"
        self.import_config.write_text(
            '[meta]\nschema_version = 1\nstatus = "confirmed"\ncolumn_mapping = ["A"]\n',
            encoding="utf-8",
        )
        self.out = self.root / "output" / "ship1"
        self.out.mkdir(parents=True)
        (self.out / fill.SHIPMENT_FILE).write_text(json.dumps(shipment_data()), encoding="utf-8")
        (self.out / fill.XLSX_FILE).write_bytes(b"xlsx")
        handoff.write_manifest(self.out)
        self.settings = {
            "paths": {"output": "output"},
            "rpa": {"single_instance_lock_name": "Global\\Test"},
            "import": {
                "skip_top_rows": 1,
                "default_vfd": "13",
                "default_tariff_treatment": "2",
                "default_country_of_origin": "CN",
            },
        }

    def write_field_config(self, *, automation):
        lines = ["[meta]", "schema_version = 1", f"automation_enabled = {str(automation).lower()}"]
        for name, spec in FIELD_CONFIG.items():
            if name == "meta" or "locator" not in spec:
                continue
            loc = spec["locator"]
            lines += [
                f"[{name}]",
                'status = "verified"',
                f'screen = "{spec["screen"]}"',
                f'type = "{spec["type"]}"',
                f'locator = {{ title = "{loc["title"]}", control_type = "Edit" }}',
            ]
        self.field_config.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def run_fill(self, platform="win32", connect=None, write_log=None):
        import main
        from src.rpa import safety, windows

        candata = FakeCandata()
        steps = Steps(
            say=lambda m: None,
            confirm=lambda p: "go",
            bring_to_front=lambda: candata.root,
            popup_check=lambda stage: lambda: None,
            text_actions=candata.text_actions,
            autocomplete_actions=candata.autocomplete_actions,
            import_lines=lambda xlsx, rows, total, on_ok: rows,
            wait_seconds=0.01,
        )
        with (
            patch.object(main, "PROJECT_ROOT", self.root),
            patch.object(main, "FIELD_CONFIG", self.field_config),
            patch.object(main, "IMPORT_CONFIG", self.import_config),
            patch.object(main.sys, "platform", platform),
            patch.object(windows, "connect", connect or (lambda *a: (guard(), steps))),
            patch.object(safety, "acquire_single_instance_lock", lambda name: 1),
            patch.object(fill, "write_fill_log", write_log or fill.write_fill_log),
            patch("builtins.print") as printed,
        ):
            code = main.fill(self.settings, Path("inbox/ship1"))
        return code, " ".join(str(c.args[0]) for c in printed.call_args_list)

    def test_a_run_writes_the_log_and_exits_0(self):
        code, printed = self.run_fill()
        self.assertEqual(code, 0)
        self.assertIn("done: stopped before submission", printed)
        self.assertIn("type by hand: eta, shipper", printed)
        log = (self.out / fill.FILL_LOG).read_text(encoding="utf-8")
        self.assertIn("Imported 2 of 2 lines", log)

    def test_automation_off_is_a_settings_error(self):
        self.write_field_config(automation=False)
        code, printed = self.run_fill()
        self.assertEqual(code, 1)
        self.assertIn("automation_enabled", printed)
        self.assertFalse((self.out / fill.FILL_LOG).exists())

    def test_no_extract_output_needs_a_person(self):
        (self.out / fill.SHIPMENT_FILE).unlink()
        code, printed = self.run_fill()
        self.assertEqual(code, 4)
        self.assertIn("run `python main.py extract` first", printed)

    def test_a_bad_import_setting_is_a_settings_error(self):
        del self.settings["import"]["default_vfd"]
        code, printed = self.run_fill()
        self.assertEqual(code, 1)
        self.assertIn("default_vfd", printed)

    def test_only_on_windows(self):
        code, printed = self.run_fill(platform="darwin")
        self.assertEqual(code, 1)
        self.assertIn("Windows", printed)

    def test_no_candata_window_needs_a_person(self):
        from src.rpa.windows import CandataNotFound

        def connect(*args):
            raise CandataNotFound("no Candata window found")

        code, printed = self.run_fill(connect=connect)
        self.assertEqual(code, 4)
        self.assertIn("no Candata window found", printed)

    def test_no_pywinauto_is_a_settings_error(self):
        def connect(*args):
            raise ImportError("No module named 'pywinauto'")

        code, printed = self.run_fill(connect=connect)
        self.assertEqual(code, 1)
        self.assertIn("install requirements-fill.txt", printed)

    def test_a_stopped_run_exits_4_and_still_writes_the_log(self):
        def connect(*args):
            g = guard()
            g.stop("'esc' was pressed")
            return g, Steps(
                say=lambda m: None,
                confirm=lambda p: "go",
                bring_to_front=lambda: None,
                popup_check=None,
                text_actions=None,
                autocomplete_actions=None,
                import_lines=None,
            )

        code, printed = self.run_fill(connect=connect)
        self.assertEqual(code, 4)
        self.assertIn("stopped: header: 'esc' was pressed", printed)
        self.assertTrue((self.out / fill.FILL_LOG).exists())

    def test_the_log_is_written_while_the_run_goes(self):
        writes = []
        real = fill.write_fill_log

        def write_log(output_dir, text):
            writes.append(text)
            return real(output_dir, text)

        code, _ = self.run_fill(write_log=write_log)
        self.assertEqual(code, 0)
        self.assertIn("Not finished", writes[0])
        self.assertIn("Reached the end", writes[-1])
        self.assertGreater(len(writes), 3)

    def test_a_log_that_cannot_be_written_is_printed_instead(self):
        real = fill.write_fill_log

        def write_log(output_dir, text):
            if "Reached the end" in text:  # only the final write fails
                raise OSError("disk full")
            return real(output_dir, text)

        code, printed = self.run_fill(write_log=write_log)
        self.assertEqual(code, 4)
        self.assertIn("could not write", printed)
        self.assertIn("# Fill log: ship1", printed)

    def test_an_unpaired_xlsx_needs_a_person(self):
        (self.out / fill.XLSX_FILE).write_bytes(b"another extract")
        code, printed = self.run_fill()
        self.assertEqual(code, 4)
        self.assertIn("does not match fill_manifest.json", printed)

    def test_fill_does_not_need_the_inbox_folder(self):
        import main

        args = main.parse_args(["fill", "inbox/not-on-this-computer"])
        self.assertEqual(args.shipment.name, "not-on-this-computer")


if __name__ == "__main__":
    unittest.main()
