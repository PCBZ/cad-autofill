"""Offline tests for src/fill.py and `main.py fill`: a fake Candata (controls, UI
actions, the person's answers), no pywinauto, no real clicks or keys."""

import datetime as dt
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src import fill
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
from src.rpa.safety import SafetyGuard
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
    """run_fill against a FakeCandata, with the person's answers and an import result."""

    def __init__(self, candata=None, *, answers=None, imported=2, bring=None):
        self.candata = candata or FakeCandata()
        self.answers = iter(answers or ["go", "go", "go"])
        self.said: list[str] = []
        self.imports: list[tuple] = []
        self.imported = imported
        self.guard = guard()
        self.bring = bring

    def import_lines(self, xlsx, rows, total):
        self.imports.append((xlsx, rows, total))
        if isinstance(self.imported, Exception):
            raise self.imported
        return self.imported

    def bring_to_front(self):
        if self.bring:
            self.bring(self.guard)
        return self.candata.root

    def __call__(self, ship=None, config=FIELD_CONFIG):
        steps = Steps(
            say=self.said.append,
            confirm=lambda prompt: next(self.answers),
            bring_to_front=self.bring_to_front,
            text_actions=self.candata.text_actions,
            autocomplete_actions=self.candata.autocomplete_actions,
            import_lines=self.import_lines,
            wait_seconds=0.01,
        )
        return run_fill(ship or shipment(), config, Path("x.xlsx"), self.guard, steps)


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
        with self.assertRaisesRegex(FillSettingsError, "unknown screen"):
            self.check(self.config(packages={"screen": "parties"}))

    def test_the_import_controls_must_be_confirmed(self):
        with self.assertRaisesRegex(FillSettingsError, "import_controls"):
            self.check(FIELD_CONFIG, {"meta": {"status": "draft"}})


class LoadShipmentTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def write(self, data=None, *, xlsx=True):
        path = self.dir / fill.SHIPMENT_FILE
        path.write_text(json.dumps(data or shipment_data()), encoding="utf-8")
        if xlsx:
            (self.dir / fill.XLSX_FILE).write_bytes(b"xlsx")
        return path

    def test_a_finished_extract_loads(self):
        self.write()
        self.assertEqual(len(load_shipment(self.dir).lines), 2)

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

    def test_no_xlsx(self):
        self.write(xlsx=False)
        with self.assertRaisesRegex(FillInputError, "invoice_lines.xlsx does not exist"):
            load_shipment(self.dir)

    def test_an_xlsx_older_than_the_shipment(self):
        path = self.write()
        xlsx = self.dir / fill.XLSX_FILE
        os.utime(xlsx, (path.stat().st_mtime - 60,) * 2)
        with self.assertRaisesRegex(FillInputError, "older than shipment.json"):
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
        self.assertEqual(run.imports, [(Path("x.xlsx"), 2, 3.25)])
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

    def run_fill(self, platform="win32", connect=None):
        import main
        from src.rpa import safety, windows

        candata = FakeCandata()
        steps = Steps(
            say=lambda m: None,
            confirm=lambda p: "go",
            bring_to_front=lambda: candata.root,
            text_actions=candata.text_actions,
            autocomplete_actions=candata.autocomplete_actions,
            import_lines=lambda xlsx, rows, total: rows,
            wait_seconds=0.01,
        )
        with (
            patch.object(main, "PROJECT_ROOT", self.root),
            patch.object(main, "FIELD_CONFIG", self.field_config),
            patch.object(main, "IMPORT_CONFIG", self.import_config),
            patch.object(main.sys, "platform", platform),
            patch.object(windows, "connect", connect or (lambda *a: (guard(), steps))),
            patch.object(safety, "acquire_single_instance_lock", lambda name: 1),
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

    def test_a_stopped_run_exits_4_and_still_writes_the_log(self):
        def connect(*args):
            g = guard()
            g.stop("'esc' was pressed")
            return g, Steps(
                say=lambda m: None,
                confirm=lambda p: "go",
                bring_to_front=lambda: None,
                text_actions=None,
                autocomplete_actions=None,
                import_lines=None,
            )

        code, printed = self.run_fill(connect=connect)
        self.assertEqual(code, 4)
        self.assertIn("stopped: header: 'esc' was pressed", printed)
        self.assertTrue((self.out / fill.FILL_LOG).exists())

    def test_fill_does_not_need_the_inbox_folder(self):
        import main

        args = main.parse_args(["fill", "inbox/not-on-this-computer"])
        self.assertEqual(args.shipment.name, "not-on-this-computer")


if __name__ == "__main__":
    unittest.main()
