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
    resolve_control,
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


class ResolveControlTests(unittest.TestCase):
    def test_returns_the_single_control(self):
        control = FakeCtrl("Bill of Lading", "Edit")
        tree = root(control)
        field = {"locator": {"title": "Bill of Lading", "control_type": "Edit"}}
        self.assertIs(resolve_control(tree, "bl_number", field), control)

    def test_raises_when_missing(self):
        field = {"locator": {"title": "Bill of Lading", "control_type": "Edit"}}
        with self.assertRaises(FieldCheckError):
            resolve_control(root(), "bl_number", field)

    def test_raises_when_ambiguous(self):
        tree = root(FakeCtrl("Bill of Lading", "Edit"), FakeCtrl("Bill of Lading", "Edit"))
        field = {"locator": {"title": "Bill of Lading", "control_type": "Edit"}}
        with self.assertRaises(FieldCheckError):
            resolve_control(tree, "bl_number", field)

    def test_raises_for_targets(self):
        field = {
            "targets": [
                {"part": "vessel", "title": "Vessel", "control_type": "Edit"},
                {"part": "voyage", "title": "Voyage Number", "control_type": "Edit"},
            ]
        }
        with self.assertRaises(FieldCheckError):
            resolve_control(root(), "vessel_voyage", field)

    def test_raises_for_a_relation_expecting_two(self):
        label = FakeCtrl("ETA Date", "Text")
        value_pane = FakeCtrl(children=[FakeCtrl("", "Edit"), FakeCtrl("", "Edit")])
        tree = root(FakeCtrl(children=[label, value_pane]))
        field = {
            "candidate": {
                "label": "ETA Date",
                "control_type": "Edit",
                "relation": "date_and_time_in_labeled_container",
            }
        }
        with self.assertRaises(FieldCheckError):
            resolve_control(tree, "eta", field)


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
    def test_same_row_right_finds_the_labels_direct_sibling(self):
        label = FakeCtrl("Carrier", "Text")
        value = FakeCtrl("", "Edit")  # the next sibling after the label
        tree = root(FakeCtrl(children=[label, value]))
        candidate = {"label": "Carrier", "control_type": "Edit"}
        self.assertEqual(same_row_right_in_field_container(tree, candidate), [value])

    def test_same_row_right_finds_a_label_that_is_a_direct_child_of_root(self):
        # No intervening Group/Pane between root and the label itself: root's
        # own children must be scanned too, not just its descendants'.
        label = FakeCtrl("Carrier", "Text")
        value = FakeCtrl("", "Edit")
        tree = root(label, value)
        candidate = {"label": "Carrier", "control_type": "Edit"}
        self.assertEqual(same_row_right_in_field_container(tree, candidate), [value])

    def test_same_row_right_finds_an_edit_nested_in_a_wrapper_pane(self):
        # Candata's real layout: the label's next sibling is a wrapper Pane, and
        # the Edit is nested inside it, not a direct sibling of the label.
        label = FakeCtrl("Weight", "Text")
        value = FakeCtrl("", "Edit")
        wrapper_pane = FakeCtrl("", "Pane", children=[value])
        tree = root(FakeCtrl(children=[label, wrapper_pane]))
        candidate = {"label": "Weight", "control_type": "Edit"}
        self.assertEqual(same_row_right_in_field_container(tree, candidate), [value])

    def test_same_row_right_ignores_an_adjacent_fields_pane_in_a_shared_container(self):
        # The real bug this guards against: Port and Port of Exit sit on the
        # same row of one shared "Details" Group, each as its own label
        # immediately followed by its own value pane. A row/geometry-based
        # match picked up both fields' panes as "same row, to the right" of
        # Port, and reported it ambiguous; list order does not have that
        # problem, since each label's OWN next sibling is unambiguous.
        port_label = FakeCtrl("Port", "Text")
        port_value = FakeCtrl("", "Edit")
        port_of_exit_label = FakeCtrl("Port of Exit", "Text")
        port_of_exit_value = FakeCtrl("", "Edit")
        details = FakeCtrl(
            children=[port_label, port_value, port_of_exit_label, port_of_exit_value]
        )
        tree = root(details)
        candidate = {"label": "Port", "control_type": "Edit"}
        self.assertEqual(same_row_right_in_field_container(tree, candidate), [port_value])

    def test_same_row_right_with_no_next_sibling_is_missing(self):
        label = FakeCtrl("Carrier", "Text")
        tree = root(FakeCtrl(children=[label]))
        candidate = {"label": "Carrier", "control_type": "Edit"}
        self.assertEqual(same_row_right_in_field_container(tree, candidate), [])

    def test_ambiguous_label_resolves_no_candidate(self):
        # Two "Carrier" labels: the relation can't pick one, so it finds nothing
        # rather than guessing.
        tree = root(FakeCtrl("Carrier", "Text"), FakeCtrl("Carrier", "Text"))
        candidate = {"label": "Carrier", "control_type": "Edit"}
        self.assertEqual(same_row_right_in_field_container(tree, candidate), [])

    def test_direct_edit_child_of_container_following_label(self):
        # Candata's real layout: the quantity Edit and the nested packaging-code
        # Edit are both inside the "Count" field's own value pane (the label's
        # next sibling), not siblings of the label itself.
        label = FakeCtrl("Count", "Text")
        direct_edit = FakeCtrl("3", "Edit")
        nested_container = FakeCtrl(children=[FakeCtrl("CT", "Edit")])
        value_pane = FakeCtrl(children=[direct_edit, nested_container])
        container = FakeCtrl(children=[label, value_pane])
        tree = root(container)
        candidate = {"label": "Count", "control_type": "Edit"}
        self.assertEqual(
            direct_edit_child_of_container_following_label(tree, candidate), [direct_edit]
        )

    def test_nested_packaging_edit_in_count_container(self):
        label = FakeCtrl("Count", "Text")
        direct_edit = FakeCtrl("3", "Edit")
        nested_edit = FakeCtrl("CT", "Edit")
        nested_container = FakeCtrl(children=[nested_edit])
        value_pane = FakeCtrl(children=[direct_edit, nested_container])
        container = FakeCtrl(children=[label, value_pane])
        tree = root(container)
        candidate = {"label": "Count", "control_type": "Edit"}
        self.assertEqual(nested_packaging_edit_in_count_container(tree, candidate), [nested_edit])

    def test_edit_in_container_following_label(self):
        label = FakeCtrl("Currency", "Text")
        inner_edit = FakeCtrl("", "Edit")
        wrapper = FakeCtrl(children=[inner_edit])
        value_pane = FakeCtrl(children=[wrapper])
        container = FakeCtrl(children=[label, value_pane])
        tree = root(container)
        candidate = {"label": "Currency", "control_type": "Edit"}
        found = edit_in_container_following_label(tree, candidate)
        self.assertEqual([c.control_type for c in found], ["Edit"])

    def test_edit_in_container_following_label_ignores_an_adjacent_fields_pane(self):
        # Currency's real bug: its label's parent ("Invoice Details") is a big
        # Group several fields share. Scoping to only the label's own next
        # sibling (not the whole Group) keeps this from also matching another
        # field's Edit elsewhere in that Group.
        label = FakeCtrl("Currency", "Text")
        value_pane = FakeCtrl(children=[FakeCtrl("", "Edit")])
        other_label = FakeCtrl("Place", "Text")
        other_pane = FakeCtrl(children=[FakeCtrl("", "Edit")])
        group = FakeCtrl(children=[label, value_pane, other_label, other_pane])
        tree = root(group)
        candidate = {"label": "Currency", "control_type": "Edit"}
        found = edit_in_container_following_label(tree, candidate)
        self.assertEqual(len(found), 1)

    def test_date_and_time_in_labeled_container_wants_exactly_two(self):
        label = FakeCtrl("ETA Date", "Text")
        date_box = FakeCtrl("", "Edit")
        time_box = FakeCtrl("", "Edit")
        value_pane = FakeCtrl(children=[date_box, time_box])
        container = FakeCtrl(children=[label, value_pane])
        tree = root(container)
        candidate = {"label": "ETA Date", "control_type": "Edit"}
        self.assertEqual(
            set(date_and_time_in_labeled_container(tree, candidate)), {date_box, time_box}
        )

    def test_date_and_time_ignores_an_adjacent_date_fields_pane(self):
        # ETA Date's real bug: its label's parent ("Dates") holds several date
        # fields in a row each. Scoping to only ETA Date's own next sibling
        # keeps this from also matching Direct Shipment Date's boxes.
        other_label = FakeCtrl("Direct Shipment Date", "Text")
        other_pane = FakeCtrl(children=[FakeCtrl("", "Edit")])
        label = FakeCtrl("ETA Date", "Text")
        date_box = FakeCtrl("", "Edit")
        time_box = FakeCtrl("", "Edit")
        value_pane = FakeCtrl(children=[date_box, time_box])
        container = FakeCtrl(children=[other_label, other_pane, label, value_pane])
        tree = root(container)
        candidate = {"label": "ETA Date", "control_type": "Edit"}
        self.assertEqual(
            set(date_and_time_in_labeled_container(tree, candidate)), {date_box, time_box}
        )

    def test_date_and_time_with_only_one_box_is_missing(self):
        label = FakeCtrl("ETA Date", "Text")
        date_box = FakeCtrl("", "Edit")
        value_pane = FakeCtrl(children=[date_box])
        container = FakeCtrl(children=[label, value_pane])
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
