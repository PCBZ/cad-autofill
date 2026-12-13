"""Offline tests for the pure parts of tools/demo_import.py and tools/demo_rpa_safety.py:
popup rules, settings checks, control lookup failures. No Windows UI access."""

import unittest

from src.rpa.importer import ImporterError
from src.rpa.locate import ConfigError, FieldCheckError
from src.rpa.safety import WindowId
from tools import demo_import
from tools.demo_import import DIALOG_CLASS, MENU_CLASS, CandataUI, PopupPolicy, _import_settings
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


class ControlLookupTests(unittest.TestCase):
    def test_a_control_that_cannot_be_found_is_an_importer_error(self):
        ui = CandataUI.__new__(CandataUI)
        ui._config = {"ok_button": {"screen": "main"}}
        ui._main = object()
        ui._controls = {}

        def not_found(root, name, field):
            raise FieldCheckError("no Button named 'Okk'")

        original = demo_import.resolve_control
        demo_import.resolve_control = not_found
        try:
            with self.assertRaisesRegex(ImporterError, "cannot find ok_button"):
                ui.control("ok_button")
        finally:
            demo_import.resolve_control = original


class DemoRpaSafetyTests(unittest.TestCase):
    def test_a_title_match_is_allowed_only_while_unique(self):
        one = [WindowId(1, "Main"), WindowId(2, "Candata Find")]
        self.assertEqual(_expected_windows(one, {1}, ["candata"]), {1, 2})
        two = [*one, WindowId(3, "Candata Find")]
        self.assertEqual(_expected_windows(two, {1}, ["candata"]), {1})


if __name__ == "__main__":
    unittest.main()
