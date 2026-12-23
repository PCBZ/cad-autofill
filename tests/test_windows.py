"""Offline tests for the pywinauto glue in src/rpa/windows.py that `main.py fill` uses:
`connect`, finding Candata, the popup check and the UI actions. pywinauto, the
window list and the screen are faked; nothing touches a real window."""

import re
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
    def find(self, candidates, owners=None):
        owners = owners or {}
        with (
            patch.object(windows, "enumerate_windows", lambda: candidates),
            patch.object(windows, "window_facts", lambda hwnd: (True, "X", owners.get(hwnd, 0))),
        ):
            return windows.find_candata()

    def test_an_owned_dialog_listed_first_is_not_the_main_window(self):
        importer = Candidate(0x20, "Details Importer", 42, "Candata.exe", False)
        self.assertEqual(self.find([importer, CANDATA], owners={0x20: 0x10}), CANDATA)

    def test_two_windows_that_could_be_the_main_one(self):
        other = Candidate(0x30, "Candata - Search", 42, "Candata.exe", False)
        with self.assertRaisesRegex(CandataNotFound, "more than one Candata window"):
            self.find([CANDATA, other])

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

        on_ok = []
        with patch.object(windows, "import_lines", import_lines):
            self.assertEqual(steps.import_lines(Path("x.xlsx"), 3, 9.5, lambda: on_ok.append(1)), 3)
        (guard_, xlsx, rows, settings, kwargs) = calls[0]
        self.assertIs(guard_, guard)
        self.assertEqual((xlsx, rows), (Path("x.xlsx"), 3))
        self.assertEqual(settings.skip_top_rows, 1)
        self.assertEqual(settings.column_mapping, ("A", "B"))
        self.assertEqual(kwargs["expected_total"], 9.5)
        self.assertEqual(kwargs["dialog_wait_seconds"], 3)
        self.assertEqual(kwargs["import_wait_seconds"], 7)
        self.assertEqual(kwargs["check_popups"].policy.main_hwnd, 0x10)
        kwargs["on_ok"]()
        self.assertEqual(on_ok, [1])

    def test_each_stage_gets_a_popup_check_with_its_own_baseline(self):
        _, steps, _ = self.connect()
        with patch.object(windows, "window_facts", lambda hwnd: (True, "SWT_Window0", 0)):
            check = steps.popup_check("header")  # baseline: the main window
        check()  # only the baseline window is open: no stop
        later = [WindowId(0x10, "Candata"), WindowId(0x99, "Error")]
        with (
            patch.object(windows, "candata_windows", lambda pid: later),
            patch.object(windows, "describe", lambda hwnd: "hwnd"),
            patch.object(windows, "save_screenshot", lambda path, say: True),
            self.assertRaisesRegex(StopRun, "fill_popup_header.png"),
        ):
            check()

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
    def run_check(self, later, *, saved=True, import_titles=None):
        """A check whose baseline is the main window, run once `later` windows are
        open too. Records the screenshots taken and what was said in self.shots and
        self.said."""
        open_windows = [[WindowId(1, "Candata")], [WindowId(1, "Candata"), *later]]
        self.shots, self.said = [], []
        guard = windows.SafetyGuard(42, register=lambda *a: None, unregister=lambda h: None)

        def screenshot(path, say):
            self.shots.append(path)
            return saved

        with (
            patch.object(windows, "candata_windows", lambda pid: open_windows.pop(0)),
            patch.object(windows, "window_facts", lambda hwnd: (True, "SWT_Window0", 0)),
            patch.object(windows, "describe", lambda hwnd: f"hwnd={hwnd}"),
            patch.object(windows, "save_screenshot", screenshot),
        ):
            check = windows.popup_check(
                guard,
                42,
                ["Candata"],
                Path("shots/p.png"),
                import_titles=import_titles,
                say=self.said.append,
            )
            check()

    def test_an_unexpected_window_stops_the_run_with_a_screenshot(self):
        with self.assertRaisesRegex(StopRun, "unexpected window 'Error'.*screenshot saved"):
            self.run_check([WindowId(9, "Error")])
        self.assertEqual(self.shots, [Path("shots/p.png")])
        self.assertEqual(self.said, ["unexpected window: hwnd=9"])

    def test_a_failed_screenshot_is_not_reported_as_saved(self):
        shot = re.escape(str(Path("shots/p.png")))  # shots\p.png on Windows
        with self.assertRaisesRegex(StopRun, f"could not save a screenshot to {shot}"):
            self.run_check([WindowId(9, "Error")], saved=False)

    def test_the_import_dialogs_pass_only_in_the_import_stage(self):
        importer = WindowId(9, "Details Importer")
        self.run_check([importer], import_titles=TITLES)  # no stop
        with self.assertRaises(StopRun):
            self.run_check([importer])


DIALOG = WindowId(0x77, "")  # Candata's untitled dialog after OK (issue #82)
FACTS = {0x77: (True, windows.DIALOG_CLASS, 0x10)}


class ImportWithChecksTests(unittest.TestCase):
    """The import every caller runs: Candata's untitled dialog passes only after OK
    and must close once the import is checked; every window seen after OK is said."""

    def setUp(self):
        self.open = [WindowId(0x10, "Candata")]
        self.said: list[str] = []
        patches = [
            patch.object(windows, "candata_windows", lambda pid: list(self.open)),
            patch.object(
                windows, "window_facts", lambda hwnd: FACTS.get(hwnd, (True, "SWT_Window0", 0))
            ),
            patch.object(windows, "describe", lambda hwnd: f"hwnd={hwnd:#x}"),
            patch.object(windows, "save_screenshot", lambda path, say: True),
            patch.object(windows, "import_actions", lambda ui: None),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def run_import(self, fake_import, *, stop_before_ok=False, on_ok=lambda: None):
        guard = windows.SafetyGuard(42, register=lambda *a: None, unregister=lambda h: None)

        def import_lines(guard_, actions, xlsx, rows, settings, **kwargs):
            self.kwargs = kwargs
            return fake_import(kwargs["check_popups"], kwargs["on_ok"])

        with patch.object(windows, "import_lines", import_lines):
            return windows.import_with_checks(
                guard,
                SimpleNamespace(titles=TITLES),
                SimpleNamespace(pid=42, hwnd=0x10),
                Path("x.xlsx"),
                3,
                None,
                expected_windows=["Candata"],
                screenshot_path=Path("shots/p.png"),
                expected_total=None,
                dialog_wait_seconds=0,
                import_wait_seconds=1,
                stop_before_ok=stop_before_ok,
                on_ok=on_ok,
                say=self.said.append,
            )

    def test_the_untitled_dialog_after_ok_passes_and_is_said(self):
        oks = []

        def fake_import(check, on_ok):
            check()
            on_ok()
            self.open.append(DIALOG)
            check()
            self.open.remove(DIALOG)
            return 3

        self.assertEqual(self.run_import(fake_import, on_ok=lambda: oks.append(1)), 3)
        self.assertEqual(oks, [1])
        (line,) = self.said
        self.assertRegex(
            line,
            r"^Window seen after OK: hwnd=0x77 title='' class='#32770' "
            r"owner=the Candata main window, seen \d+\.\d-\d+\.\d s after OK \(1 check\(s\)\)$",
        )

    def test_the_same_dialog_before_ok_stops_the_run(self):
        def fake_import(check, on_ok):
            self.open.append(DIALOG)
            check()

        with self.assertRaisesRegex(StopRun, "unexpected window"):
            self.run_import(fake_import)
        self.assertEqual(self.said, ["unexpected window: hwnd=0x77"])

    def test_a_dialog_still_open_once_the_import_is_checked_stops_the_run(self):
        def fake_import(check, on_ok):
            on_ok()
            self.open.append(DIALOG)
            check()
            return 3

        with self.assertRaisesRegex(StopRun, "untitled import window to close"):
            self.run_import(fake_import)
        self.assertIn("Window seen after OK: hwnd=0x77", self.said[-1])

    def test_the_windows_seen_after_ok_are_said_when_the_import_fails(self):
        def fake_import(check, on_ok):
            on_ok()
            self.open.append(DIALOG)
            check()
            raise ImporterError("imported 2 row(s), expected 3")

        with self.assertRaisesRegex(ImporterError, "imported 2"):
            self.run_import(fake_import)
        self.assertIn("hwnd=0x77", self.said[-1])

    def test_no_new_window_after_ok(self):
        def fake_import(check, on_ok):
            on_ok()
            check()
            return 3

        self.run_import(fake_import)
        self.assertEqual(self.said, ["Windows seen after OK: none besides those open before"])

    def test_a_rehearsal_never_clicks_ok_and_says_nothing_about_it(self):
        def fake_import(check, on_ok):
            check()
            return 3

        self.assertEqual(self.run_import(fake_import, stop_before_ok=True), 3)
        self.assertTrue(self.kwargs["stop_before_ok"])
        self.assertEqual(self.said, [])

    def test_seen_after_ok_counts_checks_and_times_from_ok(self):
        times = iter([10.0, 10.5, 11.3])
        guard = windows.SafetyGuard(42, register=lambda *a: None, unregister=lambda h: None)
        check = windows.popup_check(
            guard,
            42,
            ["Candata"],
            Path("shots/p.png"),
            main_hwnd=0x10,
            say=self.said.append,
            clock=lambda: next(times),
        )
        check.import_started()
        self.open.append(WindowId(0x88, "Progress Information"))
        check.policy.allowed_titles.add("Progress Information")
        check()
        check()
        (line,) = check.seen_after_ok()
        self.assertEqual(
            line,
            "hwnd=0x88 title='Progress Information' class='SWT_Window0' owner=0x0, "
            "seen 0.5-1.3 s after OK (2 check(s))",
        )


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


class CandataUITests(unittest.TestCase):
    """CandataUI finds the import dialogs by title among Candata's own windows."""

    def setUp(self):
        self.importer = Ctrl(
            "Details Importer",
            "Window",
            [Ctrl("OK", "Button"), Ctrl("File Name", "Edit", value="C:\\x.xlsx")],
        )
        self.windows = [CANDATA, Candidate(0x20, "Details Importer", 42, "Candata.exe", False)]
        self.facts = {0x10: (True, "SWT_Window0", 0), 0x20: (True, "#32770", 0x10)}
        config = {
            **IMPORT_CONFIG,
            "ok_button": {
                "screen": "importer",
                "locator": {"title": "OK", "control_type": "Button"},
            },
            "file_name": {
                "screen": "importer",
                "locator": {"title": "File Name", "control_type": "Edit"},
            },
        }
        for p in (
            patch.object(windows, "enumerate_windows", lambda: self.windows),
            patch.object(windows, "window_facts", lambda hwnd: self.facts[hwnd]),
        ):
            p.start()
            self.addCleanup(p.stop)
        pywinauto = fake_pywinauto({0x20: self.importer})
        self.ui = windows.CandataUI(pywinauto, config, "main root", 42, "uia")

    def test_finds_an_open_dialog_by_title(self):
        self.assertEqual(self.ui.hwnd(IMPORTER), 0x20)
        self.assertIsNone(self.ui.hwnd(windows.FILE_DIALOG))
        self.assertEqual(self.ui.root("main"), ("main root", 0))
        root, hwnd = self.ui.root(IMPORTER)
        self.assertEqual((root.name, hwnd), ("Details Importer", 0x20))
        self.assertIs(self.ui.root(IMPORTER)[0], root)  # cached per handle

    def test_a_dialog_that_is_not_open(self):
        with self.assertRaisesRegex(ImporterError, "'Select input file' is not open"):
            self.ui.root(windows.FILE_DIALOG)

    def test_two_dialogs_with_the_same_title(self):
        self.windows.append(Candidate(0x21, "Details Importer", 42, "Candata.exe", False))
        self.facts[0x21] = (True, "#32770", 0x10)
        with self.assertRaisesRegex(ImporterError, "2 windows titled 'Details Importer'"):
            self.ui.hwnd(IMPORTER)

    def test_finds_an_open_menu(self):
        self.assertIsNone(self.ui.hwnd(windows.COLUMN_MENU))
        self.windows.append(Candidate(0x30, "", 42, "Candata.exe", False))
        self.facts[0x30] = (True, windows.MENU_CLASS, 0)
        self.assertEqual(self.ui.hwnd(windows.COLUMN_MENU), 0x30)
        self.windows.append(Candidate(0x31, "", 42, "Candata.exe", False))
        self.facts[0x31] = (True, windows.MENU_CLASS, 0)
        with self.assertRaisesRegex(ImporterError, "2 menus open"):
            self.ui.menu_hwnd()

    def test_controls_are_resolved_once_and_read(self):
        ok = self.ui.control("ok_button")
        self.assertIs(self.ui.control("ok_button"), ok)
        self.assertEqual(self.ui.read("file_name", windows._text), "C:\\x.xlsx")
        self.assertEqual(windows._text(ok), "OK")

    def test_a_read_that_fails_twice_is_an_importer_error(self):
        def broken(ctrl):
            raise RuntimeError("COM error")

        with self.assertRaisesRegex(ImporterError, "cannot read file_name: COM error"):
            self.ui.read("file_name", broken)

    def test_a_read_that_fails_once_is_retried_with_a_fresh_control(self):
        calls = []

        def flaky(ctrl):
            calls.append(ctrl)
            if len(calls) == 1:
                raise RuntimeError("stale")
            return "read"

        self.assertEqual(self.ui.read("file_name", flaky), "read")


class WindowHelpersTests(unittest.TestCase):
    def test_candata_windows_are_its_visible_restored_ones(self):
        listed = [
            CANDATA,
            Candidate(0x20, "Hidden", 42, "Candata.exe", False),
            Candidate(0x30, "Minimized", 42, "Candata.exe", True),
            Candidate(0x40, "Notes", 7, "notepad.exe", False),
        ]
        visible = {0x10: True, 0x20: False, 0x30: True, 0x40: True}
        with (
            patch.object(windows, "enumerate_windows", lambda: listed),
            patch.object(windows, "window_facts", lambda h: (visible[h], "X", 0)),
        ):
            self.assertEqual(windows.candata_windows(42), [WindowId(0x10, "Candata")])
            self.assertIn("hwnd=0x10 class='X' visible=True owner=0x0", windows.describe(0x10))

    def test_save_screenshot_reports_whether_it_worked(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "shots" / "p.png"
            taken = []
            fake = SimpleNamespace(screenshot=taken.append)
            with patch.dict(sys.modules, {"pyautogui": fake}):
                self.assertTrue(windows.save_screenshot(path, say=lambda m: None))
            self.assertEqual(taken, [str(path)])

            def fail(name):
                raise OSError("no display")

            said = []
            with patch.dict(sys.modules, {"pyautogui": SimpleNamespace(screenshot=fail)}):
                self.assertFalse(windows.save_screenshot(path, say=said.append))
            self.assertIn("no display", said[0])

    def test_read_value_falls_back_to_the_window_text(self):
        class NoValue(Ctrl):
            def get_value(self):
                raise RuntimeError("no ValuePattern")

        box = NoValue("", "Edit", value="shown")
        self.assertEqual(windows._read_value(windows.PywinautoView(box)), "shown")

    def test_the_candidate_list_can_be_a_window_of_its_own(self):
        item = Ctrl("USD", "ListItem")
        popup = Ctrl("", "Pane", [Ctrl("", "List", [item])])
        listed = [
            Candidate(0x50, "", 42, "Candata.exe", False),
            Candidate(0x60, "", 7, "notepad.exe", False),
        ]
        box = windows.PywinautoView(Ctrl("", "Edit"))
        with (
            patch.dict(sys.modules, {"pywinauto": fake_pywinauto({0x50: popup})}),
            patch.object(windows, "enumerate_windows", lambda: listed),
        ):
            (found,) = windows.find_candidate_list("uia", 42, box)
        self.assertEqual(found.name, "USD")

    def test_no_candidate_list_anywhere(self):
        box = windows.PywinautoView(Ctrl("", "Edit"))
        with (
            patch.dict(sys.modules, {"pywinauto": fake_pywinauto({})}),
            patch.object(windows, "enumerate_windows", list),
        ):
            self.assertEqual(windows.find_candidate_list("uia", 42, box), [])


@unittest.skipUnless(sys.platform == "win32", "real Win32 calls")
class RealWin32Tests(unittest.TestCase):
    def test_window_facts_of_no_window(self):
        self.assertEqual(windows.window_facts(0), (False, "", 0))
        self.assertFalse(windows.is_visible(0))


if __name__ == "__main__":
    unittest.main()
