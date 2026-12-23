"""Offline tests for the pure parts of src/rpa/windows.py (moved there from
tools/demo_import.py) and tools/demo_rpa_safety.py: popup rules, settings checks,
control lookup failures, the focus wait. No Windows UI access."""

import unittest

from src.rpa import windows
from src.rpa.importer import ImporterError
from src.rpa.locate import ConfigError, FieldCheckError
from src.rpa.safety import SafetyGuard, StopRun, WindowId
from src.rpa.windows import DIALOG_CLASS, MENU_CLASS, CandataUI, PopupPolicy, wait_for_focus
from src.rpa.windows import import_settings as _import_settings
from tools.demo_rpa_safety import _expected_windows

IMPORTER = "Details Importer"
FILE_DIALOG = "Select input file"
PROGRESS = "Progress Information"
MAIN = 1


def policy(facts: dict[int, tuple[bool, str, int]]) -> PopupPolicy:
    return PopupPolicy(
        {MAIN},
        {IMPORTER, FILE_DIALOG, PROGRESS},
        importer_title=IMPORTER,
        file_dialog_title=FILE_DIALOG,
        single_use_titles={IMPORTER, FILE_DIALOG},
        facts=lambda hwnd: facts.get(hwnd, (True, "SWT_Window0", 0)),
    )


class PopupPolicyTests(unittest.TestCase):
    def test_baseline_and_allowed_dialogs_pass(self):
        p = policy({})
        current = [WindowId(MAIN, "Candata"), WindowId(2, IMPORTER), WindowId(3, PROGRESS)]
        self.assertEqual(p.unexpected(current), [])

    def test_an_unknown_window_is_unexpected(self):
        p = policy({})
        bad = WindowId(9, "Error")
        self.assertEqual(p.unexpected([WindowId(MAIN, "Candata"), bad]), [bad])

    def test_two_windows_with_an_allowed_title_are_both_unexpected(self):
        p = policy({})
        current = [WindowId(2, PROGRESS), WindowId(3, PROGRESS)]
        self.assertEqual(p.unexpected(current), current)

    def test_a_new_window_reusing_the_file_dialog_title_after_it_closed_is_unexpected(self):
        p = policy({})
        self.assertEqual(p.unexpected([WindowId(2, IMPORTER), WindowId(3, FILE_DIALOG)]), [])
        self.assertEqual(p.unexpected([WindowId(2, IMPORTER)]), [])  # the dialog closed
        impostor = WindowId(4, FILE_DIALOG)
        self.assertEqual(p.unexpected([WindowId(2, IMPORTER), impostor]), [impostor])

    def test_progress_boxes_may_come_and_go_with_new_handles(self):
        p = policy({})
        self.assertEqual(p.unexpected([WindowId(5, PROGRESS)]), [])
        self.assertEqual(p.unexpected([WindowId(6, PROGRESS)]), [])

    def test_a_popup_menu_passes_only_while_the_importer_is_open(self):
        menu = WindowId(7, "")
        p = policy({7: (True, MENU_CLASS, 0)})
        self.assertEqual(p.unexpected([WindowId(2, IMPORTER), menu]), [])
        self.assertEqual(p.unexpected([menu]), [menu])

    def test_file_dialog_helpers_pass_but_its_message_boxes_do_not(self):
        helper, box = WindowId(8, ""), WindowId(9, FILE_DIALOG)
        p = policy({8: (True, "DirectUIHWND", 3), 9: (True, DIALOG_CLASS, 3)})
        dialog = WindowId(3, FILE_DIALOG)
        self.assertEqual(p.unexpected([dialog, helper]), [])
        self.assertIn(box, p.unexpected([dialog, box]))

    def test_tooltips_and_shadows_pass(self):
        p = policy({8: (True, "tooltips_class32", 0), 9: (True, "SysShadow", 0)})
        self.assertEqual(p.unexpected([WindowId(8, ""), WindowId(9, "")]), [])


class ImportDialogTests(unittest.TestCase):
    """Issue #82: Candata's untitled dialog after OK passes only while importing."""

    def policy(self, facts):
        p = policy(facts)
        p.main_hwnd = MAIN
        return p

    def test_passes_only_while_importing(self):
        dialog = WindowId(9, "")
        p = self.policy({9: (True, DIALOG_CLASS, MAIN)})
        self.assertEqual(p.unexpected([dialog]), [dialog])  # before OK
        p.importing = True
        self.assertEqual(p.unexpected([dialog]), [])
        p.importing = False
        self.assertEqual(p.unexpected([dialog]), [dialog])  # after the import

    def test_only_an_untitled_dialog_owned_by_the_main_window(self):
        titled, other_owner, other_class = WindowId(9, "Error"), WindowId(10, ""), WindowId(11, "")
        p = self.policy(
            {
                9: (True, DIALOG_CLASS, MAIN),
                10: (True, DIALOG_CLASS, 5),
                11: (True, "SWT_Window0", MAIN),
            }
        )
        p.importing = True
        current = [titled, other_owner, other_class]
        self.assertEqual(p.unexpected(current), current)
        self.assertEqual(p.import_dialogs(current), [])

    def test_without_a_main_window_nothing_passes(self):
        dialog = WindowId(9, "")
        p = policy({9: (True, DIALOG_CLASS, MAIN)})
        p.importing = True
        self.assertEqual(p.unexpected([dialog]), [dialog])

    def test_import_dialogs_lists_the_visible_ones_outside_the_baseline(self):
        shown, hidden = WindowId(9, ""), WindowId(10, "")
        p = self.policy({9: (True, DIALOG_CLASS, MAIN), 10: (False, DIALOG_CLASS, MAIN)})
        self.assertEqual(p.import_dialogs([WindowId(MAIN, "Candata"), shown, hidden]), [shown])


class ImportSettingsTests(unittest.TestCase):
    CONFIG = {"meta": {"column_mapping": ["A", "B"]}}

    def settings(self, skip):
        return {
            "import": {
                "skip_top_rows": skip,
                "default_vfd": "13",
                "default_tariff_treatment": "2",
                "default_country_of_origin": "CN",
            }
        }

    def test_the_default_skip_rows_is_valid(self):
        self.assertEqual(_import_settings(self.settings(1), self.CONFIG).skip_top_rows, 1)

    def test_a_skip_rows_that_is_not_a_whole_number_is_a_config_error(self):
        for bad in ("one", 1.5, -1, True):
            with self.subTest(bad=bad), self.assertRaisesRegex(ConfigError, "skip_top_rows"):
                _import_settings(self.settings(bad), self.CONFIG)

    def test_a_missing_or_malformed_column_mapping_is_a_config_error(self):
        for bad in (
            {},
            {"meta": {}},
            {"meta": {"column_mapping": 5}},
            {"meta": {"column_mapping": []}},
            {"meta": {"column_mapping": ["A", " "]}},
            {"meta": {"column_mapping": ["A", 2]}},
        ):
            with self.subTest(bad=bad), self.assertRaisesRegex(ConfigError, "column_mapping"):
                _import_settings(self.settings(1), bad)


class ControlLookupTests(unittest.TestCase):
    def test_a_control_that_cannot_be_found_is_an_importer_error(self):
        ui = CandataUI.__new__(CandataUI)
        ui._config = {"ok_button": {"screen": "main"}}
        ui._main = object()
        ui._controls = {}

        def not_found(root, name, field):
            raise FieldCheckError("no Button named 'Okk'")

        original = windows.resolve_control
        windows.resolve_control = not_found
        try:
            with self.assertRaisesRegex(ImporterError, "cannot find ok_button"):
                ui.control("ok_button")
        finally:
            windows.resolve_control = original


class WaitForFocusTests(unittest.TestCase):
    def guard(self, foreground):
        return SafetyGuard(
            7, register=lambda *a: None, unregister=lambda h: None, get_foreground_pid=foreground
        )

    def test_returns_at_once_when_candata_is_in_front(self):
        said = []
        wait_for_focus(self.guard(lambda: 7), 7, say=said.append)
        self.assertEqual(said, [])

    def test_waits_until_candata_comes_to_the_front(self):
        pids = iter([1, 1, 7])
        sleeps = []
        wait_for_focus(self.guard(lambda: next(pids)), 7, say=lambda m: None, sleep=sleeps.append)
        self.assertEqual(sleeps, [0.2])

    def test_gives_up_after_the_timeout_and_leaves_the_stop_to_check_focus(self):
        now = iter([0, 0, 5, 11])
        guard = self.guard(lambda: 1)
        wait_for_focus(
            guard, 7, 10, say=lambda m: None, clock=lambda: next(now), sleep=lambda s: None
        )
        with self.assertRaises(StopRun):
            guard.check_focus()

    def test_esc_ends_the_wait(self):
        guard = self.guard(lambda: 1)
        guard.stop("'esc' was pressed")
        with self.assertRaises(StopRun):
            wait_for_focus(guard, 7, say=lambda m: None)


class DemoRpaSafetyTests(unittest.TestCase):
    def test_a_title_match_is_allowed_only_while_unique(self):
        one = [WindowId(1, "Main"), WindowId(2, "Candata Find")]
        self.assertEqual(_expected_windows(one, {1}, ["candata"]), {1, 2})
        two = [*one, WindowId(3, "Candata Find")]
        self.assertEqual(_expected_windows(two, {1}, ["candata"]), {1})


if __name__ == "__main__":
    unittest.main()
