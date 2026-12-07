"""Offline tests for src.rpa.importer: a fake import dialog, no pywinauto, no
Candata, no real keypresses or clicks."""

import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from src.rpa.importer import ImportActions, ImporterError, import_lines
from src.rpa.safety import SafetyGuard, StopRun


def guard(target_pid: int = 1234) -> SafetyGuard:
    # get_foreground_pid is faked so check_focus() never depends on real OS
    # window state (there is no real Candata window in these tests).
    return SafetyGuard(target_pid, get_foreground_pid=lambda: target_pid)


class FakeDialog:
    """A fake file-open dialog plus a fake import result: tracks what was
    clicked/typed, and what each read returns. type_keys appends unescaped
    text, like a real box accumulating keystrokes after Ctrl+A cleared it."""

    def __init__(self, *, row_count: int | None = 0):
        self.import_clicked = False
        self.open_clicked = False
        self.path_box_clicked = False
        self.path_selected = False
        self.path = ""
        self.typed_chunks: list[str] = []
        self.dialog_open = False
        self.override_read_path: str | None = None
        self.row_count = row_count  # None: import not finished yet

    def actions(self) -> ImportActions:
        def click_import_button():
            self.import_clicked = True
            self.dialog_open = True

        def click_path_box():
            self.path_box_clicked = True

        def select_all_path():
            self.path_selected = True
            self.path = ""

        def type_keys(chunk):
            self.typed_chunks.append(chunk)
            self.path += re.sub(r"\{(.)\}", r"\1", chunk)

        def read_path():
            return self.override_read_path if self.override_read_path is not None else self.path

        def click_open():
            self.open_clicked = True
            self.dialog_open = False

        return ImportActions(
            click_import_button=click_import_button,
            dialog_is_open=lambda: self.dialog_open,
            click_path_box=click_path_box,
            select_all_path=select_all_path,
            type_keys=type_keys,
            read_path=read_path,
            click_open=click_open,
            read_row_count=lambda: self.row_count,
        )


class ImportLinesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.xlsx = Path(self.tmp.name) / "invoice_lines.xlsx"
        self.xlsx.write_bytes(b"fake xlsx")

    def test_imports_and_verifies_the_row_count(self):
        dialog = FakeDialog(row_count=2)
        imported = import_lines(guard(), dialog.actions(), self.xlsx, 2)
        self.assertEqual(imported, 2)
        self.assertTrue(dialog.import_clicked)
        self.assertTrue(dialog.open_clicked)
        self.assertTrue(dialog.path_box_clicked)
        self.assertTrue(dialog.path_selected)
        self.assertEqual(dialog.path, str(self.xlsx.resolve()))

    def test_missing_xlsx_stops_before_any_click(self):
        missing = Path(self.tmp.name) / "does_not_exist.xlsx"
        dialog = FakeDialog()
        with self.assertRaises(ImporterError):
            import_lines(guard(), dialog.actions(), missing, 2)
        self.assertFalse(dialog.import_clicked)

    def test_path_read_back_mismatch_stops(self):
        dialog = FakeDialog(row_count=2)
        dialog.override_read_path = "something else entirely"
        with self.assertRaises(ImporterError):
            import_lines(guard(), dialog.actions(), self.xlsx, 2)
        self.assertFalse(dialog.open_clicked)  # never pressed Open on a wrong path

    def test_dialog_never_appearing_times_out(self):
        dialog = FakeDialog()
        actions = dialog.actions()
        actions.dialog_is_open = lambda: False  # never opens
        with self.assertRaises(StopRun):
            import_lines(guard(), actions, self.xlsx, 2, dialog_wait_seconds=0.05)

    def test_row_count_mismatch_stops(self):
        dialog = FakeDialog(row_count=3)
        with self.assertRaises(ImporterError) as ctx:
            import_lines(guard(), dialog.actions(), self.xlsx, 2)
        self.assertIn("imported 3", str(ctx.exception))
        self.assertIn("expected 2", str(ctx.exception))

    def test_import_never_finishing_times_out(self):
        dialog = FakeDialog(row_count=None)  # never becomes ready
        with self.assertRaises(StopRun):
            import_lines(guard(), dialog.actions(), self.xlsx, 2, import_wait_seconds=0.05)

    def test_esc_during_the_import_wait_stops(self):
        dialog = FakeDialog(row_count=None)
        g = guard()
        calls = []

        def read_row_count():
            calls.append(1)
            if len(calls) == 2:
                g.stop("'esc' was pressed")

        actions = dialog.actions()
        actions.read_row_count = read_row_count
        with self.assertRaises(StopRun):
            import_lines(g, actions, self.xlsx, 2, import_wait_seconds=5)
        self.assertLess(len(calls), 10)

    def test_special_characters_in_the_path_are_escaped_when_typed(self):
        tricky_dir = Path(self.tmp.name) / "Invoices (2026)"
        tricky_dir.mkdir()
        xlsx = tricky_dir / "invoice_lines.xlsx"
        xlsx.write_bytes(b"fake xlsx")
        dialog = FakeDialog(row_count=1)
        import_lines(guard(), dialog.actions(), xlsx, 1)
        self.assertTrue(any("{" in chunk for chunk in dialog.typed_chunks))
        self.assertEqual(dialog.path, str(xlsx.resolve()))

    def test_typing_happens_in_chunks_with_a_stop_check_between(self):
        dialog = FakeDialog(row_count=1)
        import_lines(guard(), dialog.actions(), self.xlsx, 1, chunk_size=4)
        self.assertGreater(len(dialog.typed_chunks), 1)

    def test_zero_expected_rows_is_still_checked_exactly(self):
        # Not a real case (an invoice always has at least one line), but the
        # comparison must not special-case 0 either way.
        dialog = FakeDialog(row_count=1)
        with self.assertRaises(ImporterError):
            import_lines(guard(), dialog.actions(), self.xlsx, 0)

    def test_an_actual_zero_row_count_is_reported_promptly_not_timed_out(self):
        # A genuine "Candata imported 0 rows" must reach the comparison as soon
        # as it is read, not be mistaken for "not ready yet" and wait out the
        # whole timeout before stopping some other way.
        dialog = FakeDialog(row_count=0)
        with self.assertRaises(ImporterError) as ctx:
            import_lines(guard(), dialog.actions(), self.xlsx, 2, import_wait_seconds=5)
        self.assertIn("imported 0", str(ctx.exception))

    def test_focus_lost_before_clicking_the_import_button_stops_before_it(self):
        dialog = FakeDialog(row_count=1)
        current_pid = [1234]
        g = SafetyGuard(1234, get_foreground_pid=lambda: current_pid[0])
        real_is_file = Path.is_file

        def is_file_then_lose_focus(path_self):
            # xlsx.is_file() is the last thing checked before the first click.
            result = real_is_file(path_self)
            current_pid[0] = 9999
            return result

        with mock.patch.object(Path, "is_file", is_file_then_lose_focus):
            with self.assertRaises(StopRun):
                import_lines(g, dialog.actions(), self.xlsx, 1)
        self.assertFalse(dialog.import_clicked)

    def test_focus_lost_before_clicking_the_path_box_stops_before_it(self):
        dialog = FakeDialog(row_count=1)
        current_pid = [1234]
        g = SafetyGuard(1234, get_foreground_pid=lambda: current_pid[0])

        def lose_focus_and_escape(text):
            current_pid[0] = 9999
            return text

        with mock.patch("src.rpa.importer.escape_for_type_keys", side_effect=lose_focus_and_escape):
            with self.assertRaises(StopRun):
                import_lines(g, dialog.actions(), self.xlsx, 1)
        self.assertFalse(dialog.path_box_clicked)

    def test_focus_lost_while_reading_the_path_back_stops_before_open_is_clicked(self):
        dialog = FakeDialog(row_count=1)
        current_pid = [1234]
        g = SafetyGuard(1234, get_foreground_pid=lambda: current_pid[0])
        actions = dialog.actions()
        real_read_path = actions.read_path

        def read_path_then_lose_focus():
            value = real_read_path()
            current_pid[0] = 9999  # some other window took focus during the read
            return value

        actions.read_path = read_path_then_lose_focus
        with self.assertRaises(StopRun):
            import_lines(g, actions, self.xlsx, 1)
        self.assertFalse(dialog.open_clicked)

    def test_stop_set_exactly_as_the_row_count_becomes_ready_still_wins(self):
        dialog = FakeDialog(row_count=None)
        g = guard()

        def read_row_count():
            dialog.row_count = 2
            g.stop("'esc' was pressed")
            return dialog.row_count

        actions = dialog.actions()
        actions.read_row_count = read_row_count
        with self.assertRaises(StopRun):
            import_lines(g, actions, self.xlsx, 2, import_wait_seconds=5)

    def test_focus_is_checked_before_every_click_and_poll(self):
        dialog = FakeDialog(row_count=1)
        g = guard()
        checks = []
        real_check_focus = g.check_focus

        def counting_check_focus():
            checks.append(1)
            real_check_focus()

        g.check_focus = counting_check_focus
        import_lines(g, dialog.actions(), self.xlsx, 1)
        self.assertGreater(len(checks), 5)

    def test_check_popups_is_called_throughout(self):
        dialog = FakeDialog(row_count=1)
        calls = []
        import_lines(guard(), dialog.actions(), self.xlsx, 1, check_popups=lambda: calls.append(1))
        self.assertGreater(len(calls), 5)

    def test_check_popups_raising_stops_the_run(self):
        dialog = FakeDialog(row_count=1)

        def boom():
            raise RuntimeError("unexpected window")

        with self.assertRaises(RuntimeError):
            import_lines(guard(), dialog.actions(), self.xlsx, 1, check_popups=boom)
        self.assertFalse(dialog.import_clicked)


if __name__ == "__main__":
    unittest.main()
