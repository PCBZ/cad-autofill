"""Offline tests for the pywinauto glue in src/rpa/windows.py that `main.py fill` uses:
`connect`, finding Candata, the popup check and the UI actions. pywinauto, the
window list and the screen are faked; nothing touches a real window."""

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from src.rpa import windows
from src.rpa.importer import IMPORTER, ImporterError
from src.rpa.safety import StopRun, WindowId
from src.rpa.windows import CandataNotFound
from tools.scan_candata_controls import Candidate

IMPORT_CONFIG = {
    "meta": {
        "schema_version": 1,
        "status": "confirmed",
        "backend": "uia",
        "importer_title": "Details Importer",
        "file_dialog_title": "Select input file",
        "progress_title": "Progress Information",
        "column_mapping": ["A", "B"],
    }
}
SETTINGS = {
    "timeouts": {"control_wait_seconds": 3, "import_wait_seconds": 7, "focus_wait_seconds": 0},
    "rpa": {"expected_windows": ["Candata"]},
    "import": {
        "skip_top_rows": 1,
        "default_vfd": "13",
        "default_tariff_treatment": "2",
        "default_country_of_origin": "CN",
    },
}
CANDATA = Candidate(hwnd=0x10, title="Candata", pid=42, exe="Candata.exe", minimized=False)


class Ctrl:
    """A fake pywinauto wrapper: records clicks and keys, holds a value."""

    def __init__(self, name="", control_type="", children=(), value=""):
        self.element_info = SimpleNamespace(name=name, control_type=control_type)
        self._children = list(children)
        self.value = value
        self.actions: list[str] = []

    def children(self):
        return self._children

    def parent(self):
        return None

    def rectangle(self):
        return None

    def click_input(self):
        self.actions.append("click")

    def type_keys(self, keys, with_spaces=False):
        self.actions.append(keys)

    def get_value(self):
        return self.value

    def window_text(self):
        return self.value

    def is_enabled(self):
        return True


class FakeDesktop:
    def __init__(self, windows_by_hwnd):
        self.windows_by_hwnd = windows_by_hwnd

    def window(self, handle):
        ctrl = self.windows_by_hwnd[handle]
        return SimpleNamespace(wrapper_object=lambda: ctrl)


def fake_pywinauto(windows_by_hwnd):
    return SimpleNamespace(Desktop=lambda backend: FakeDesktop(windows_by_hwnd))


class FindCandataTests(unittest.TestCase):
    def find(self, candidates):
        with patch.object(windows, "enumerate_windows", lambda: candidates):
            return windows.find_candata()

    def test_picks_the_candata_window(self):
        other = Candidate(1, "Notes", 7, "notepad.exe", False)
        self.assertEqual(self.find([other, CANDATA]), CANDATA)

    def test_no_candata_window(self):
        with self.assertRaisesRegex(CandataNotFound, "start Candata"):
            self.find([Candidate(1, "Notes", 7, "notepad.exe", False)])

    def test_a_minimized_candata_window(self):
        minimized = Candidate(0x10, "Candata", 42, "Candata.exe", True)
        with self.assertRaisesRegex(CandataNotFound, "minimized"):
            self.find([minimized])


class ConnectTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.out = Path(tmp.name)
        self.main_window = Ctrl("Candata", "Window")
        patches = [
            patch.dict(sys.modules, {"pywinauto": fake_pywinauto({0x10: self.main_window})}),
            patch.object(windows, "find_candata", lambda: CANDATA),
            patch.object(windows, "candata_windows", lambda pid: [WindowId(0x10, "Candata")]),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def connect(self):
        said = []
        guard, steps = windows.connect(
            SETTINGS, IMPORT_CONFIG, self.out, say=said.append, confirm=lambda p: "go"
        )
        return guard, steps, said

    def test_the_guard_watches_candata(self):
        guard, steps, said = self.connect()
        self.assertEqual(guard.target_pid, 42)
        self.assertEqual(steps.wait_seconds, 3)
        self.assertIn("pid 42", said[0])

    def test_bring_to_front_returns_the_main_window_once_candata_is_in_front(self):
        guard, steps, _ = self.connect()
        guard._get_foreground_pid = lambda: 42
        self.assertIs(steps.bring_to_front()._ctrl, self.main_window)

    def test_bring_to_front_stops_if_candata_never_comes_to_the_front(self):
        guard, steps, _ = self.connect()
        guard._get_foreground_pid = lambda: 7
        with self.assertRaises(StopRun):
            steps.bring_to_front()

    def test_the_import_gets_the_settings_and_a_popup_check(self):
        guard, steps, _ = self.connect()
        calls = []

        def import_lines(guard_, actions, xlsx, rows, settings, **kwargs):
            calls.append((guard_, xlsx, rows, settings, kwargs))
            kwargs["check_popups"]()  # only the baseline window is open: no stop
            return rows

        with patch.object(windows, "import_lines", import_lines):
            self.assertEqual(steps.import_lines(Path("x.xlsx"), 3, 9.5), 3)
        (guard_, xlsx, rows, settings, kwargs) = calls[0]
        self.assertIs(guard_, guard)
        self.assertEqual((xlsx, rows), (Path("x.xlsx"), 3))
        self.assertEqual(settings.skip_top_rows, 1)
        self.assertEqual(settings.column_mapping, ("A", "B"))
        self.assertEqual(kwargs["expected_total"], 9.5)
        self.assertEqual(kwargs["dialog_wait_seconds"], 3)
        self.assertEqual(kwargs["import_wait_seconds"], 7)

    def test_field_actions_act_on_the_control(self):
        _, steps, _ = self.connect()
        box = Ctrl("Bill of Lading", "Edit", value="EXAMPLE")
        view = windows.PywinautoView(box)
        actions = steps.text_actions("bl_number")
        actions.click_input(view)
        actions.select_all(view)
        actions.type_keys(view, "AB")
        self.assertEqual(box.actions, ["click", "^a", "AB"])
        self.assertEqual(actions.read_value(view), "EXAMPLE")

    def test_autocomplete_actions_select_a_candidate_from_a_list_beside_the_box(self):
        _, steps, _ = self.connect()
        item = Ctrl("USD", "ListItem")
        box = Ctrl("", "Edit")
        pane = Ctrl("", "Pane", [box, Ctrl("", "List", [item])])
        view = windows.PywinautoView(box)
        view.parent = lambda: windows.PywinautoView(pane)
        actions = steps.autocomplete_actions("currency")
        (candidate,) = actions.list_candidates(view)
        self.assertEqual(candidate.name, "USD")
        actions.select_candidate(candidate)
        self.assertEqual(item.actions, ["click"])


TITLES = {
    IMPORTER: "Details Importer",
    windows.FILE_DIALOG: "Select input file",
    windows.PROGRESS: "Progress Information",
}


class PopupCheckTests(unittest.TestCase):
    def test_an_unexpected_window_stops_the_run_with_a_screenshot(self):
        open_windows = [[WindowId(1, "Candata")], [WindowId(1, "Candata"), WindowId(9, "Error")]]
        shots, said = [], []
        guard = windows.SafetyGuard(42, register=lambda *a: None, unregister=lambda h: None)
        with (
            patch.object(windows, "candata_windows", lambda pid: open_windows.pop(0)),
            patch.object(windows, "window_facts", lambda hwnd: (True, "SWT_Window0", 0)),
            patch.object(windows, "describe", lambda hwnd: f"hwnd={hwnd}"),
            patch.object(windows, "save_screenshot", lambda path, say: shots.append(path)),
        ):
            check = windows.popup_check(
                guard, 42, TITLES, ["Candata"], Path("shots/p.png"), say=said.append
            )
            with self.assertRaisesRegex(StopRun, "unexpected window 'Error'"):
                check()
        self.assertEqual(shots, [Path("shots/p.png")])
        self.assertEqual(said, ["unexpected window: hwnd=9"])


class ImportActionsTests(unittest.TestCase):
    def ui(self, importer, menu=None):
        ui = SimpleNamespace(
            root=lambda screen: (windows.PywinautoView(importer), 5),
            menu_hwnd=lambda: 6 if menu else None,
            _desktop=FakeDesktop({6: menu}),
            hwnd=lambda window: 5,
            read=lambda name, fn: fn(Ctrl(name, "Edit", value="12")),
            control=lambda name: Ctrl(name, "Button"),
        )
        return windows.import_actions(ui)

    def importer(self):
        self.headings = [Ctrl("", "HeaderItem"), Ctrl("A", "HeaderItem"), Ctrl("X", "HeaderItem")]
        rows = [Ctrl("", "ListItem"), Ctrl("", "ListItem")]
        return Ctrl("Details Importer", "Window", [*self.headings, *rows])

    def test_reads_the_preview_without_the_row_number_column(self):
        actions = self.ui(self.importer())
        self.assertEqual(actions.column_mapping(), ["A", "X"])
        self.assertEqual(actions.preview_rows(), 2)
        self.assertTrue(actions.window_open(IMPORTER))
        self.assertEqual(actions.read_text("lines"), "12")

    def test_opens_a_column_menu_and_chooses_an_option(self):
        option = Ctrl("B", "MenuItem")
        actions = self.ui(self.importer(), menu=Ctrl("", "Menu", [option]))
        actions.open_column_menu(1)
        self.assertEqual(self.headings[2].actions, ["click"])
        actions.choose_column("B")
        self.assertEqual(option.actions, ["click"])

    def test_a_column_the_preview_does_not_have(self):
        with self.assertRaisesRegex(ImporterError, "no column 3"):
            self.ui(self.importer()).open_column_menu(2)

    def test_an_option_the_menu_does_not_have(self):
        actions = self.ui(self.importer(), menu=Ctrl("", "Menu", [Ctrl("C", "MenuItem")]))
        with self.assertRaisesRegex(ImporterError, "0 option"):
            actions.choose_column("B")

    def test_a_menu_that_closed(self):
        with self.assertRaisesRegex(ImporterError, "closed"):
            self.ui(self.importer()).choose_column("B")


if __name__ == "__main__":
    unittest.main()
