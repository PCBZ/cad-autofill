"""Offline tests for src.rpa.importer: a fake Candata Details Importer, no pywinauto,
no Candata, no real keypresses or clicks."""

import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from src.rpa.importer import (
    FILE_DIALOG_PATH,
    IMPORT_BUTTON,
    OK_BUTTON,
    ImportActions,
    ImporterError,
    ImportSettings,
    import_lines,
)
from src.rpa.safety import SafetyGuard, StopRun

MAPPING = ("Product Description", "Product Number", "Classification", "Quantity", "Total Value")
SETTINGS = ImportSettings(
    skip_top_rows=1,
    defaults=(
        ("default_vfd", "13"),
        ("default_tariff_treatment", "2"),
        ("default_country_of_origin", "CN"),
    ),
    column_mapping=MAPPING,
)


def guard(target_pid: int = 1234) -> SafetyGuard:
    # get_foreground_pid is faked so check_focus() never depends on real OS
    # window state (there is no real Candata window in these tests).
    return SafetyGuard(target_pid, get_foreground_pid=lambda: target_pid)


class FakeCandata:
    """An empty CCI plus its Details Importer and file dialog, behaving the way the
    real ones did on the machine: the preview shows the heading row until Skip Rows
    Top is 1, typed text accumulates after select-all clears a box, and OK imports
    the previewed rows."""

    def __init__(
        self, *, data_rows: int = 2, total: str = "3.00", mapping=MAPPING, progress_polls: int = 0
    ):
        self.data_rows = data_rows
        self.total_after_import = total
        self.mapping = list(mapping)
        self.windows: set[str] = set()
        self.text = {"lines": "0", "total_amount": "0.00", "file_name": "", "skip_top_rows": "0"}
        self.enabled = {IMPORT_BUTTON: True}
        self.clicks: list[str] = []
        self.typed: dict[str, list[str]] = {}
        self.override_text: dict[str, str] = {}
        # Like the real "Progress Information" box: up for this many polls after
        # Open and after OK, the preview empty and the importer locked meanwhile.
        self.progress_polls = progress_polls
        self.progress_left = 0
        self.acted_while_busy: list[str] = []
        self.menu_column: int | None = None  # the column whose heading menu is open
        self.menu_options = {"Ignore", *MAPPING, "HS Code", "Country Of Origin"}

    def preview(self) -> int:
        if not self.text["file_name"] or self.progress_left:
            return 0
        return self.data_rows + 1 - int(self.text["skip_top_rows"] or 0)

    def window_open(self, name: str) -> bool:
        if name == "progress":
            if self.progress_left:
                self.progress_left -= 1
                return True
            return False
        return name in self.windows

    def actions(self) -> ImportActions:
        def click(control):
            if self.progress_left:
                self.acted_while_busy.append(control)
            self.clicks.append(control)
            if control == IMPORT_BUTTON:
                self.windows.add("importer")
            elif control == "browse_button":
                self.windows.add("file_dialog")
            elif control == "file_dialog_open":
                self.windows.discard("file_dialog")
                self.text["file_name"] = self.text.get(FILE_DIALOG_PATH, "")
                self.progress_left = self.progress_polls
            elif control == OK_BUTTON:
                self.windows.discard("importer")
                self.text["lines"] = str(self.preview())
                self.text["total_amount"] = self.total_after_import
                self.progress_left = self.progress_polls
            elif control == "cancel_button":
                self.windows.discard("importer")

        def select_all(control):
            if self.progress_left:
                self.acted_while_busy.append(control)
            self.text[control] = ""

        def type_keys(control, chunk):
            if self.progress_left:
                self.acted_while_busy.append(control)
            self.typed.setdefault(control, []).append(chunk)
            self.text[control] = self.text.get(control, "") + re.sub(r"\{(.)\}", r"\1", chunk)

        def read_text(control):
            return self.override_text.get(control, self.text.get(control, ""))

        def open_column_menu(column):
            if self.progress_left:
                self.acted_while_busy.append(f"column {column}")
            self.clicks.append(f"column {column}")
            self.menu_column = column
            self.windows.add("column_menu")

        def choose_column(option):
            self.clicks.append(option)
            if option not in self.menu_options:
                raise RuntimeError(f"no {option!r} in the menu")
            self.mapping[self.menu_column] = option
            self.windows.discard("column_menu")

        return ImportActions(
            window_open=self.window_open,
            is_enabled=lambda control: self.enabled.get(control, True),
            click=click,
            select_all=select_all,
            type_keys=type_keys,
            read_text=read_text,
            column_mapping=lambda: list(self.mapping),
            preview_rows=self.preview,
            open_column_menu=open_column_menu,
            choose_column=choose_column,
        )


class ImportLinesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.xlsx = Path(self.tmp.name) / "invoice_lines.xlsx"
        self.xlsx.write_bytes(b"fake xlsx")

    def run_import(self, candata, expected_rows=2, g=None, actions=None, **kwargs):
        return import_lines(
            g or guard(),
            actions or candata.actions(),
            self.xlsx,
            expected_rows,
            SETTINGS,
            **kwargs,
        )

    def test_imports_and_verifies_count_and_total(self):
        candata = FakeCandata(data_rows=2, total="3.00")
        self.assertEqual(self.run_import(candata, expected_total=3.0), 2)
        self.assertEqual(candata.clicks[:3], [IMPORT_BUTTON, "browse_button", FILE_DIALOG_PATH])
        self.assertEqual(candata.clicks[-1], OK_BUTTON)
        self.assertEqual(candata.text["file_name"], str(self.xlsx.resolve()))
        self.assertEqual(candata.text["skip_top_rows"], "1")
        self.assertEqual(candata.text["default_vfd"], "13")
        self.assertEqual(candata.text["default_tariff_treatment"], "2")
        self.assertEqual(candata.text["default_country_of_origin"], "CN")

    def test_nothing_is_clicked_or_typed_while_the_progress_box_is_up(self):
        candata = FakeCandata(data_rows=2, progress_polls=3)
        self.assertEqual(self.run_import(candata, expected_total=3.0), 2)
        self.assertEqual(candata.acted_while_busy, [])
        self.assertEqual(candata.text["skip_top_rows"], "1")

    def test_a_progress_box_that_never_closes_times_out_before_typing(self):
        candata = FakeCandata(progress_polls=10_000)
        with self.assertRaises(StopRun):
            self.run_import(candata, import_wait_seconds=0.05)
        self.assertNotIn("skip_top_rows", candata.clicks)
        self.assertEqual(candata.acted_while_busy, [])

    def test_stop_before_ok_checks_everything_then_cancels_without_importing(self):
        candata = FakeCandata(data_rows=2)
        self.assertEqual(self.run_import(candata, stop_before_ok=True), 2)
        self.assertNotIn(OK_BUTTON, candata.clicks)
        self.assertEqual(candata.clicks[-1], "cancel_button")
        self.assertEqual(candata.windows, set())
        self.assertEqual(candata.text["lines"], "0")

    def test_stop_before_ok_still_stops_on_a_preview_mismatch_before_cancel(self):
        candata = FakeCandata(data_rows=3)
        with self.assertRaisesRegex(ImporterError, "preview shows 3 row"):
            self.run_import(candata, expected_rows=2, stop_before_ok=True)
        self.assertNotIn(OK_BUTTON, candata.clicks)
        self.assertNotIn("cancel_button", candata.clicks)

    def test_stop_before_ok_reports_lines_changing_despite_cancel(self):
        candata = FakeCandata()
        actions = candata.actions()
        real_click = actions.click

        def click(control):
            real_click(control)
            if control == "cancel_button":
                candata.text["lines"] = "2"

        actions.click = click
        with self.assertRaisesRegex(ImporterError, "changed from 0 to 2"):
            self.run_import(candata, actions=actions, stop_before_ok=True)

    def test_ignored_columns_are_set_one_by_one_before_the_preview_check(self):
        candata = FakeCandata(mapping=["Ignore"] * 5)
        self.assertEqual(self.run_import(candata, stop_before_ok=True), 2)
        self.assertEqual(candata.mapping, list(MAPPING))
        picks = candata.clicks[candata.clicks.index("column 0") : -1]
        expected = []
        for column, option in enumerate(MAPPING):
            expected += [f"column {column}", option]
        self.assertEqual(picks, expected)

    def test_columns_already_right_are_not_touched(self):
        candata = FakeCandata(mapping=[MAPPING[0], "Ignore", *MAPPING[2:]])
        self.run_import(candata, stop_before_ok=True)
        self.assertEqual([c for c in candata.clicks if c.startswith("column")], ["column 1"])

    def test_a_column_that_does_not_take_its_option_stops_before_the_preview_check(self):
        candata = FakeCandata(mapping=["Ignore"] * 5)
        actions = candata.actions()
        real_choose = actions.choose_column

        def choose(option):
            real_choose(option)
            if option == "Quantity":
                candata.mapping[3] = "Ignore"  # Candata refused it

        actions.choose_column = choose
        with self.assertRaisesRegex(ImporterError, "after setting them.*click Cancel$"):
            self.run_import(candata, actions=actions)
        self.assertNotIn(OK_BUTTON, candata.clicks)

    def test_a_menu_that_never_opens_times_out_before_choosing(self):
        candata = FakeCandata(mapping=["Ignore"] * 5)
        actions = candata.actions()
        actions.open_column_menu = lambda column: None
        with self.assertRaises(StopRun):
            self.run_import(candata, actions=actions, dialog_wait_seconds=0.05)
        self.assertNotIn(MAPPING[0], candata.clicks)
        self.assertNotIn(OK_BUTTON, candata.clicks)

    def test_a_file_with_the_wrong_number_of_columns_stops_before_any_menu(self):
        candata = FakeCandata(mapping=["Ignore"] * 4)
        with self.assertRaisesRegex(ImporterError, "shows 4 column"):
            self.run_import(candata)
        self.assertFalse(any(c.startswith("column") for c in candata.clicks))

    def test_missing_xlsx_stops_before_any_click(self):
        candata = FakeCandata()
        self.xlsx.unlink()
        with self.assertRaises(ImporterError):
            self.run_import(candata)
        self.assertEqual(candata.clicks, [])

    def test_greyed_out_import_button_stops_before_clicking_it(self):
        candata = FakeCandata()
        candata.enabled[IMPORT_BUTTON] = False
        with self.assertRaisesRegex(ImporterError, "greyed out"):
            self.run_import(candata)
        self.assertEqual(candata.clicks, [])

    def test_unreadable_lines_count_stops_before_any_click(self):
        candata = FakeCandata()
        candata.override_text["lines"] = ""
        with self.assertRaisesRegex(ImporterError, "Lines count"):
            self.run_import(candata)
        self.assertEqual(candata.clicks, [])

    def test_path_read_back_mismatch_stops_before_open(self):
        candata = FakeCandata()
        candata.override_text[FILE_DIALOG_PATH] = "something else"
        with self.assertRaisesRegex(ImporterError, "file_dialog_path shows"):
            self.run_import(candata)
        self.assertNotIn("file_dialog_open", candata.clicks)

    def test_a_default_that_does_not_read_back_stops_before_ok(self):
        candata = FakeCandata()
        candata.override_text["default_vfd"] = "1"
        with self.assertRaisesRegex(ImporterError, "default_vfd shows '1'"):
            self.run_import(candata)
        self.assertNotIn(OK_BUTTON, candata.clicks)

    def test_preview_row_count_mismatch_stops_before_ok(self):
        candata = FakeCandata(data_rows=3)
        with self.assertRaisesRegex(ImporterError, "preview shows 3 row"):
            self.run_import(candata, expected_rows=2)
        self.assertNotIn(OK_BUTTON, candata.clicks)

    def test_importer_never_appearing_times_out(self):
        candata = FakeCandata()
        actions = candata.actions()
        actions.window_open = lambda name: False
        with self.assertRaises(StopRun):
            self.run_import(candata, actions=actions, dialog_wait_seconds=0.05)
        self.assertNotIn("browse_button", candata.clicks)

    def test_importer_showing_a_different_path_times_out_before_typing_defaults(self):
        candata = FakeCandata()
        candata.override_text["file_name"] = "C:\\other.xlsx"
        with self.assertRaises(StopRun):
            self.run_import(candata, dialog_wait_seconds=0.05)
        self.assertNotIn("skip_top_rows", candata.clicks)

    def test_imported_count_mismatch_stops(self):
        candata = FakeCandata(data_rows=2)
        actions = candata.actions()
        real_click = actions.click

        def click(control):
            real_click(control)
            if control == OK_BUTTON:
                candata.text["lines"] = "1"  # Candata dropped a row on import

        actions.click = click
        with self.assertRaises(ImporterError) as ctx:
            self.run_import(candata, actions=actions)
        self.assertIn("imported 1", str(ctx.exception))
        self.assertIn("expected 2", str(ctx.exception))

    def test_lines_count_never_changing_times_out(self):
        candata = FakeCandata()
        actions = candata.actions()
        real_click = actions.click

        def click(control):
            real_click(control)
            if control == OK_BUTTON:
                candata.text["lines"] = "0"

        actions.click = click
        with self.assertRaises(StopRun):
            self.run_import(candata, actions=actions, import_wait_seconds=0.05)

    def test_total_amount_mismatch_stops(self):
        candata = FakeCandata(total="2.50")
        with self.assertRaisesRegex(ImporterError, "Total Amount is 2.50, expected 3.00"):
            self.run_import(candata, expected_total=3.0)

    def test_total_amount_with_a_thousands_separator_is_read(self):
        candata = FakeCandata(total="1,234.56")
        self.assertEqual(self.run_import(candata, expected_total=1234.56), 2)

    def test_total_is_not_checked_when_not_given(self):
        candata = FakeCandata(total="not a number")
        self.assertEqual(self.run_import(candata), 2)

    def test_special_characters_in_the_path_are_escaped_when_typed(self):
        tricky_dir = Path(self.tmp.name) / "Invoices (2026)"
        tricky_dir.mkdir()
        self.xlsx = tricky_dir / "invoice_lines.xlsx"
        self.xlsx.write_bytes(b"fake xlsx")
        candata = FakeCandata()
        self.run_import(candata)
        self.assertTrue(any("{" in chunk for chunk in candata.typed[FILE_DIALOG_PATH]))
        self.assertEqual(candata.text["file_name"], str(self.xlsx.resolve()))

    def test_typing_happens_in_chunks(self):
        candata = FakeCandata()
        self.run_import(candata, chunk_size=4)
        self.assertGreater(len(candata.typed[FILE_DIALOG_PATH]), 1)

    def test_esc_while_waiting_for_the_result_stops(self):
        candata = FakeCandata()
        g = guard()
        actions = candata.actions()
        real_read = actions.read_text
        reads = []

        def read_text(control):
            if control == "lines" and OK_BUTTON in candata.clicks:
                reads.append(1)
                g.stop("'esc' was pressed")
                return "0"
            return real_read(control)

        actions.read_text = read_text
        with self.assertRaises(StopRun):
            self.run_import(candata, g=g, actions=actions, import_wait_seconds=5)
        self.assertEqual(len(reads), 1)

    def test_stop_set_exactly_as_the_count_becomes_ready_still_wins(self):
        candata = FakeCandata()
        g = guard()
        actions = candata.actions()
        real_read = actions.read_text

        def read_text(control):
            value = real_read(control)
            if control == "lines" and OK_BUTTON in candata.clicks:
                g.stop("'esc' was pressed")
            return value

        actions.read_text = read_text
        with self.assertRaises(StopRun):
            self.run_import(candata, g=g, actions=actions)

    def test_focus_lost_before_clicking_the_import_button_stops_before_it(self):
        candata = FakeCandata()
        current_pid = [1234]
        g = SafetyGuard(1234, get_foreground_pid=lambda: current_pid[0])
        actions = candata.actions()
        real_is_enabled = actions.is_enabled

        def is_enabled_then_lose_focus(control):
            current_pid[0] = 9999
            return real_is_enabled(control)

        actions.is_enabled = is_enabled_then_lose_focus
        with self.assertRaises(StopRun):
            self.run_import(candata, g=g, actions=actions)
        self.assertEqual(candata.clicks, [])

    def test_focus_lost_while_reading_a_value_back_stops_before_the_next_click(self):
        candata = FakeCandata()
        current_pid = [1234]
        g = SafetyGuard(1234, get_foreground_pid=lambda: current_pid[0])
        actions = candata.actions()
        real_read = actions.read_text

        def read_then_lose_focus(control):
            value = real_read(control)
            if control == FILE_DIALOG_PATH:
                current_pid[0] = 9999
            return value

        actions.read_text = read_then_lose_focus
        with self.assertRaises(StopRun):
            self.run_import(candata, g=g, actions=actions)
        self.assertNotIn("file_dialog_open", candata.clicks)

    def test_focus_lost_before_typing_stops_before_the_first_key(self):
        candata = FakeCandata()
        current_pid = [1234]
        g = SafetyGuard(1234, get_foreground_pid=lambda: current_pid[0])

        def lose_focus_and_escape(text):
            current_pid[0] = 9999
            return text

        with mock.patch("src.rpa.importer.escape_for_type_keys", side_effect=lose_focus_and_escape):
            with self.assertRaises(StopRun):
                self.run_import(candata, g=g)
        self.assertEqual(candata.typed, {})

    def test_focus_and_popups_are_checked_throughout(self):
        candata = FakeCandata()
        g = guard()
        checks = []
        real_check_focus = g.check_focus

        def counting_check_focus():
            checks.append(1)
            real_check_focus()

        g.check_focus = counting_check_focus
        popups = []
        self.run_import(candata, g=g, check_popups=lambda: popups.append(1))
        self.assertGreater(len(checks), 20)
        self.assertEqual(len(checks), len(popups))

    def test_check_popups_raising_stops_the_run(self):
        candata = FakeCandata()

        def boom():
            raise RuntimeError("unexpected window")

        with self.assertRaises(RuntimeError):
            self.run_import(candata, check_popups=boom)
        self.assertEqual(candata.clicks, [])


if __name__ == "__main__":
    unittest.main()
