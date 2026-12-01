"""Offline tests for src.rpa.locate: a fake control tree, no pywinauto, no
Candata, no clicks or typing (only `.name`/`.control_type`/`.children()`/
`.parent()`/`.rectangle()` are ever read)."""

import tempfile
import unittest
from pathlib import Path

from src.rpa.locate import (
    ConfigError,
    FieldCheckError,
    PywinautoView,
    check_field,
    check_screen,
    date_and_time_in_labeled_container,
    direct_edit_child_of_container_following_label,
    edit_in_container_following_label,
    find_by_name_and_type,
    load_config,
    nested_packaging_edit_in_count_container,
    same_row_right_in_field_container,
    self_check,
)


class FakeCtrl:
    """A fake control: name, control type, children, and an optional rectangle."""

    def __init__(self, name="", control_type="", children=(), rect=None):
        self.name = name
        self.control_type = control_type
        self._children = list(children)
        self._parent = None
        self._rect = rect
        for child in self._children:
            child._parent = self

    def children(self):
        return list(self._children)

    def parent(self):
        return self._parent

    def rectangle(self):
        return self._rect


def root(*children):
    return FakeCtrl(children=children)


class FindByNameAndTypeTests(unittest.TestCase):
    def test_one_match_is_found(self):
        tree = root(FakeCtrl("Bill of Lading", "Edit"))
        self.assertEqual(len(find_by_name_and_type(tree, "Bill of Lading", "Edit")), 1)

    def test_no_match_is_missing(self):
        tree = root(FakeCtrl("Something Else", "Edit"))
        self.assertEqual(find_by_name_and_type(tree, "Bill of Lading", "Edit"), [])

    def test_two_matches_is_ambiguous(self):
        tree = root(FakeCtrl("Bill of Lading", "Edit"), FakeCtrl("Bill of Lading", "Edit"))
        self.assertEqual(len(find_by_name_and_type(tree, "Bill of Lading", "Edit")), 2)

    def test_name_must_match_exactly_not_as_a_substring(self):
        tree = root(FakeCtrl("Bill of Lading Number", "Edit"))
        self.assertEqual(find_by_name_and_type(tree, "Bill of Lading", "Edit"), [])

    def test_control_type_must_also_match(self):
        tree = root(FakeCtrl("Bill of Lading", "Text"))
        self.assertEqual(find_by_name_and_type(tree, "Bill of Lading", "Edit"), [])


class CheckFieldLocatorTests(unittest.TestCase):
    def field(self):
        return {"screen": "header", "locator": {"title": "Bill of Lading", "control_type": "Edit"}}

    def test_one_match_passes(self):
        tree = root(FakeCtrl("Bill of Lading", "Edit"))
        result = check_field(tree, "bl_number", self.field(), "header")
        self.assertEqual(
            (result.field, result.screen, result.status), ("bl_number", "header", "found")
        )

    def test_no_match_fails_as_missing(self):
        tree = root()
        result = check_field(tree, "bl_number", self.field(), "header")
        self.assertEqual(result.status, "missing")

    def test_two_matches_fail_as_ambiguous(self):
        tree = root(FakeCtrl("Bill of Lading", "Edit"), FakeCtrl("Bill of Lading", "Edit"))
        result = check_field(tree, "bl_number", self.field(), "header")
        self.assertEqual(result.status, "ambiguous")

    def test_deferred_fields_are_skipped(self):
        field = {"strategy": "deferred"}
        result = check_field(root(), "incoterms", field, "header")
        self.assertEqual(result.status, "skipped")

    def test_unknown_relation_fails(self):
        field = {
            "screen": "header",
            "candidate": {
                "label": "Weight",
                "control_type": "Edit",
                "relation": "no_such_relation",
            },
        }
        tree = root(FakeCtrl("Weight", "Text"))
        result = check_field(tree, "gross_weight", field, "header")
        self.assertEqual(result.status, "unknown_relation")

    def test_does_not_raise_for_missing_or_ambiguous(self):
        # check_field reports; it never raises for an ordinary missing/ambiguous
        # field (only self_check raises, and only after collecting every field).
        check_field(root(), "bl_number", self.field(), "header")


class TargetsTests(unittest.TestCase):
    def field(self):
        return {
            "screen": "header",
            "targets": [
                {"part": "vessel", "title": "Vessel", "control_type": "Edit"},
                {"part": "voyage", "title": "Voyage Number", "control_type": "Edit"},
            ],
        }

    def test_both_present_is_found(self):
        tree = root(FakeCtrl("Vessel", "Edit"), FakeCtrl("Voyage Number", "Edit"))
        result = check_field(tree, "vessel_voyage", self.field(), "header")
        self.assertEqual(result.status, "found")

    def test_one_missing_is_missing(self):
        tree = root(FakeCtrl("Vessel", "Edit"))
        result = check_field(tree, "vessel_voyage", self.field(), "header")
        self.assertEqual(result.status, "missing")
        self.assertIn("voyage: missing", result.detail)

    def test_one_duplicated_is_ambiguous(self):
        tree = root(
            FakeCtrl("Vessel", "Edit"),
            FakeCtrl("Voyage Number", "Edit"),
            FakeCtrl("Voyage Number", "Edit"),
        )
        result = check_field(tree, "vessel_voyage", self.field(), "header")
        self.assertEqual(result.status, "ambiguous")


class RelationTests(unittest.TestCase):
    def test_same_row_right_in_field_container(self):
        label = FakeCtrl("Carrier", "Text", rect=(0, 0, 50, 20))
        value = FakeCtrl("", "Edit", rect=(60, 0, 150, 20))  # same row, to the right
        tree = root(FakeCtrl(children=[label, value]))
        candidate = {"label": "Carrier", "control_type": "Edit"}
        self.assertEqual(same_row_right_in_field_container(tree, candidate), [value])

    def test_same_row_right_rejects_a_control_to_the_left(self):
        label = FakeCtrl("Carrier", "Text", rect=(60, 0, 150, 20))
        decoy = FakeCtrl("", "Edit", rect=(0, 0, 50, 20))  # same row, but to the LEFT
        tree = root(FakeCtrl(children=[label, decoy]))
        candidate = {"label": "Carrier", "control_type": "Edit"}
        self.assertEqual(same_row_right_in_field_container(tree, candidate), [])

    def test_same_row_right_rejects_a_control_on_a_different_row(self):
        label = FakeCtrl("Carrier", "Text", rect=(0, 0, 50, 20))
        other_row = FakeCtrl("", "Edit", rect=(60, 100, 150, 120))
        tree = root(FakeCtrl(children=[label, other_row]))
        candidate = {"label": "Carrier", "control_type": "Edit"}
        self.assertEqual(same_row_right_in_field_container(tree, candidate), [])

    def test_same_row_right_finds_an_edit_nested_in_a_wrapper_pane(self):
        # Candata's real layout: the label's same-row sibling is a wrapper Pane,
        # and the Edit is nested inside it, not a direct sibling of the label.
        label = FakeCtrl("Weight", "Text", rect=(0, 0, 50, 20))
        value = FakeCtrl("", "Edit", rect=(70, 0, 150, 20))
        wrapper_pane = FakeCtrl("", "Pane", children=[value], rect=(60, 0, 150, 20))
        tree = root(FakeCtrl(children=[label, wrapper_pane]))
        candidate = {"label": "Weight", "control_type": "Edit"}
        self.assertEqual(same_row_right_in_field_container(tree, candidate), [value])

    def test_same_row_right_ignores_another_fields_box_in_a_shared_container(self):
        # One big container (e.g. a section Group) holding several label/value
        # pairs: only the matching row's Edit should come back.
        label = FakeCtrl("Carrier", "Text", rect=(0, 100, 50, 120))
        value = FakeCtrl("", "Edit", rect=(60, 100, 150, 120))
        other_label = FakeCtrl("Rater", "Text", rect=(0, 200, 50, 220))
        other_value = FakeCtrl("", "Edit", rect=(60, 200, 150, 220))
        section = FakeCtrl(children=[label, value, other_label, other_value])
        tree = root(section)
        candidate = {"label": "Carrier", "control_type": "Edit"}
        self.assertEqual(same_row_right_in_field_container(tree, candidate), [value])

    def test_direct_edit_child_of_container_following_label(self):
        # Candata's real layout: label and value pane are siblings in a Group
        # several fields share; the quantity Edit and the nested packaging-code
        # Edit are both inside that one value pane, not siblings of the label.
        label = FakeCtrl("Count", "Text", rect=(0, 0, 50, 20))
        direct_edit = FakeCtrl("3", "Edit", rect=(60, 0, 100, 20))
        nested_container = FakeCtrl(children=[FakeCtrl("CT", "Edit")])
        value_pane = FakeCtrl(children=[direct_edit, nested_container], rect=(60, 0, 150, 20))
        container = FakeCtrl(children=[label, value_pane])
        tree = root(container)
        candidate = {"label": "Count", "control_type": "Edit"}
        self.assertEqual(
            direct_edit_child_of_container_following_label(tree, candidate), [direct_edit]
        )

    def test_nested_packaging_edit_in_count_container(self):
        label = FakeCtrl("Count", "Text", rect=(0, 0, 50, 20))
        direct_edit = FakeCtrl("3", "Edit", rect=(60, 0, 100, 20))
        nested_edit = FakeCtrl("CT", "Edit")
        nested_container = FakeCtrl(children=[nested_edit])
        value_pane = FakeCtrl(children=[direct_edit, nested_container], rect=(60, 0, 150, 20))
        container = FakeCtrl(children=[label, value_pane])
        tree = root(container)
        candidate = {"label": "Count", "control_type": "Edit"}
        self.assertEqual(nested_packaging_edit_in_count_container(tree, candidate), [nested_edit])

    def test_edit_in_container_following_label(self):
        label = FakeCtrl("Currency", "Text", rect=(0, 0, 50, 20))
        inner_edit = FakeCtrl("", "Edit")
        wrapper = FakeCtrl(children=[inner_edit])
        value_pane = FakeCtrl(children=[wrapper], rect=(60, 0, 150, 20))
        container = FakeCtrl(children=[label, value_pane])
        tree = root(container)
        candidate = {"label": "Currency", "control_type": "Edit"}
        found = edit_in_container_following_label(tree, candidate)
        self.assertEqual([c.control_type for c in found], ["Edit"])

    def test_edit_in_container_following_label_ignores_other_fields_in_a_shared_group(self):
        # A big Group holding several fields: another field's Edit, elsewhere in
        # the same Group, must not make this ambiguous.
        label = FakeCtrl("Currency", "Text", rect=(0, 100, 50, 120))
        value_pane = FakeCtrl(children=[FakeCtrl("", "Edit")], rect=(60, 100, 150, 120))
        other_label = FakeCtrl("Place", "Text", rect=(0, 200, 50, 220))
        other_pane = FakeCtrl(children=[FakeCtrl("", "Edit")], rect=(60, 200, 150, 220))
        group = FakeCtrl(children=[label, value_pane, other_label, other_pane])
        tree = root(group)
        candidate = {"label": "Currency", "control_type": "Edit"}
        found = edit_in_container_following_label(tree, candidate)
        self.assertEqual(len(found), 1)

    def test_date_and_time_in_labeled_container_wants_exactly_two(self):
        # Nested a level deeper (in wrapper Panes), not direct siblings of the
        # label, matching Candata's real layout.
        label = FakeCtrl("ETA Date", "Text", rect=(0, 0, 50, 20))
        date_box = FakeCtrl("", "Edit", rect=(60, 0, 100, 20))
        time_box = FakeCtrl("", "Edit", rect=(110, 0, 150, 20))
        date_pane = FakeCtrl(children=[date_box])
        time_pane = FakeCtrl(children=[time_box])
        container = FakeCtrl(children=[label, date_pane, time_pane])
        tree = root(container)
        candidate = {"label": "ETA Date", "control_type": "Edit"}
        self.assertEqual(
            set(date_and_time_in_labeled_container(tree, candidate)), {date_box, time_box}
        )

    def test_date_and_time_ignores_a_different_rows_boxes(self):
        label = FakeCtrl("ETA Date", "Text", rect=(0, 0, 50, 20))
        same_row = FakeCtrl("", "Edit", rect=(60, 0, 100, 20))
        other_row = FakeCtrl("", "Edit", rect=(60, 100, 100, 120))
        container = FakeCtrl(children=[label, same_row, other_row])
        tree = root(container)
        candidate = {"label": "ETA Date", "control_type": "Edit"}
        self.assertEqual(date_and_time_in_labeled_container(tree, candidate), [same_row])

    def test_date_and_time_with_only_one_box_is_missing(self):
        label = FakeCtrl("ETA Date", "Text", rect=(0, 0, 50, 20))
        date_box = FakeCtrl("", "Edit", rect=(60, 0, 100, 20))
        container = FakeCtrl(children=[label, date_box])
        field = {
            "screen": "header",
            "candidate": {
                "label": "ETA Date",
                "control_type": "Edit",
                "relation": "date_and_time_in_labeled_container",
            },
        }
        result = check_field(root(container), "eta", field, "header")
        self.assertEqual(result.status, "missing")

    def test_ambiguous_label_resolves_no_candidate(self):
        # Two "Carrier" labels: the relation can't pick one, so it finds nothing
        # rather than guessing.
        tree = root(FakeCtrl("Carrier", "Text"), FakeCtrl("Carrier", "Text"))
        candidate = {"label": "Carrier", "control_type": "Edit"}
        self.assertEqual(same_row_right_in_field_container(tree, candidate), [])


class CheckScreenTests(unittest.TestCase):
    def test_only_fields_for_the_given_screen_are_checked(self):
        config = {
            "meta": {"schema_version": 1},
            "bl_number": {"screen": "header", "locator": {"title": "BL", "control_type": "Edit"}},
            "shipper": {"screen": "cci", "locator": {"title": "Shipper", "control_type": "Edit"}},
        }
        results = check_screen(root(FakeCtrl("BL", "Edit")), config, "header")
        self.assertEqual([r.field for r in results], ["bl_number"])


class SelfCheckTests(unittest.TestCase):
    def config(self):
        return {
            "meta": {"schema_version": 1},
            "bl_number": {
                "screen": "header",
                "locator": {"title": "Bill of Lading", "control_type": "Edit"},
            },
            "incoterms": {"strategy": "deferred"},
        }

    def test_passes_when_every_field_is_found_or_skipped(self):
        tree = root(FakeCtrl("Bill of Lading", "Edit"))
        results = self_check(tree, self.config(), "header")
        self.assertEqual({r.status for r in results}, {"found"})

    def test_raises_with_every_failing_field_named(self):
        tree = root()
        with self.assertRaises(FieldCheckError) as ctx:
            self_check(tree, self.config(), "header")
        self.assertIn("bl_number", str(ctx.exception))
        self.assertIn("missing", str(ctx.exception))


class LoadConfigTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)

    def write(self, text):
        path = Path(self.directory.name) / "header_fields.toml"
        path.write_text(text, encoding="utf-8")
        return path

    def test_valid_config_loads(self):
        path = self.write(
            '[meta]\nschema_version = 1\n\n[bl_number]\nscreen = "header"\n'
            'locator = { title = "Bill of Lading", control_type = "Edit" }\n'
        )
        config = load_config(path)
        self.assertEqual(config["meta"]["schema_version"], 1)

    def test_wrong_schema_version_is_rejected(self):
        path = self.write("[meta]\nschema_version = 2\n")
        with self.assertRaises(ConfigError):
            load_config(path)

    def test_missing_schema_version_is_rejected(self):
        path = self.write("[meta]\n")
        with self.assertRaises(ConfigError):
            load_config(path)

    def test_field_with_no_locator_candidate_or_targets_is_rejected(self):
        path = self.write('[meta]\nschema_version = 1\n\n[bl_number]\nscreen = "header"\n')
        with self.assertRaises(ConfigError):
            load_config(path)

    def test_deferred_field_needs_none_of_them(self):
        path = self.write('[meta]\nschema_version = 1\n\n[incoterms]\nstrategy = "deferred"\n')
        load_config(path)  # does not raise


class PywinautoViewTests(unittest.TestCase):
    def test_reads_never_touch_the_control_beyond_the_declared_properties(self):
        # A stand-in pywinauto-shaped object: only the attributes PywinautoView
        # is documented to read. If it ever called click_input/type_keys this
        # fake would raise AttributeError.
        class FakeElementInfo:
            name = "Bill of Lading"
            control_type = "Edit"

        class FakeRect:
            left, top, right, bottom = 1, 2, 3, 4

        class FakePywinautoCtrl:
            element_info = FakeElementInfo()

            def children(self):
                return []

            def parent(self):
                return None

            def rectangle(self):
                return FakeRect()

        view = PywinautoView(FakePywinautoCtrl())
        self.assertEqual(view.name, "Bill of Lading")
        self.assertEqual(view.control_type, "Edit")
        self.assertEqual(view.children(), [])
        self.assertIsNone(view.parent())
        self.assertEqual(view.rectangle(), (1, 2, 3, 4))


if __name__ == "__main__":
    unittest.main()
