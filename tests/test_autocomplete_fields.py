"""Offline tests for src.rpa.autocomplete_fields: fake controls, fake
candidate lists and fake UI actions, no pywinauto, no Candata, no real
keypresses or clicks."""

import re
import unittest

from src.rpa.autocomplete_fields import (
    AutocompleteActions,
    FillError,
    fill_autocomplete_field,
    fill_autocomplete_fields,
)
from src.rpa.safety import SafetyGuard, StopRun


class FakeCtrl:
    """A fake control: name, control type, children. No geometry needed here;
    autocomplete_fields only resolves a field's control and acts on it."""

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


def root(*children):
    return FakeCtrl(children=children)


class FakeCandidate:
    """A fake candidate-list item: just a name, like a View with no other
    properties the selection logic needs."""

    def __init__(self, name):
        self.name = name


class FakeBox:
    """A fake autocomplete box: tracks what was clicked/selected/typed, what
    candidate list is shown once typing is "done", and what was selected."""

    def __init__(self, initial: str = "", candidates: list[str] | None = None):
        self.value = initial
        self.clicked = False
        self.selected = False
        self.typed_chunks: list[str] = []
        self.candidates = [FakeCandidate(c) for c in (candidates or [])]
        self.candidates_ready = False  # becomes True once type_keys "opens" the list
        self.selected_candidate: FakeCandidate | None = None
        self.override_read_back: str | None = None

    def actions(self) -> AutocompleteActions:
        def click_input(ctrl):
            self.clicked = True

        def select_all(ctrl):
            self.selected = True
            self.value = ""

        def type_keys(ctrl, chunk):
            self.typed_chunks.append(chunk)
            self.value += re.sub(r"\{(.)\}", r"\1", chunk)
            self.candidates_ready = True  # typing "opens" the candidate list

        def read_value(ctrl):
            if self.selected_candidate is not None:
                return self.selected_candidate.name
            return self.override_read_back if self.override_read_back is not None else self.value

        def list_candidates(ctrl):
            return self.candidates if self.candidates_ready else []

        def select_candidate(candidate):
            self.selected_candidate = candidate

        return AutocompleteActions(
            click_input=click_input,
            select_all=select_all,
            type_keys=type_keys,
            read_value=read_value,
            list_candidates=list_candidates,
            select_candidate=select_candidate,
        )


def guard(target_pid: int = 1234) -> SafetyGuard:
    return SafetyGuard(target_pid, get_foreground_pid=lambda: target_pid)


def autocomplete_field(title: str = "Carrier") -> dict:
    return {
        "screen": "header",
        "type": "autocomplete",
        "status": "verified",
        "locator": {"title": title, "control_type": "Edit"},
    }


class FillAutocompleteFieldTests(unittest.TestCase):
    def test_fills_and_verifies_on_exact_match(self):
        box = FakeBox(candidates=["ABCD", "USD"])
        control = FakeCtrl("Carrier", "Edit")
        result = fill_autocomplete_field(
            "carrier_code", autocomplete_field(), "USD", root(control), guard(), box.actions()
        )
        self.assertEqual(result, "filled")
        self.assertTrue(box.clicked)
        self.assertTrue(box.selected)
        self.assertEqual(box.selected_candidate.name, "USD")

    def test_empty_value_is_skipped_and_box_is_untouched(self):
        box = FakeBox()
        control = FakeCtrl("Carrier", "Edit")
        result = fill_autocomplete_field(
            "carrier_code", autocomplete_field(), "", root(control), guard(), box.actions()
        )
        self.assertEqual(result, "skipped")
        self.assertFalse(box.clicked)

    def test_none_value_is_skipped(self):
        box = FakeBox()
        control = FakeCtrl("Carrier", "Edit")
        result = fill_autocomplete_field(
            "carrier_code", autocomplete_field(), None, root(control), guard(), box.actions()
        )
        self.assertEqual(result, "skipped")

    def test_no_exact_candidate_match_stops(self):
        box = FakeBox(candidates=["USDX", "CADX"])  # no exact "USD"
        control = FakeCtrl("Carrier", "Edit")
        with self.assertRaises(FillError):
            fill_autocomplete_field(
                "carrier_code", autocomplete_field(), "USD", root(control), guard(), box.actions()
            )
        self.assertIsNone(box.selected_candidate)

    def test_more_than_one_exact_match_stops(self):
        box = FakeBox(candidates=["USD", "USD"])
        control = FakeCtrl("Carrier", "Edit")
        with self.assertRaises(FillError):
            fill_autocomplete_field(
                "carrier_code", autocomplete_field(), "USD", root(control), guard(), box.actions()
            )

    def test_never_presses_enter_to_select(self):
        # select_candidate is called, not a type_keys("{ENTER}") or similar.
        box = FakeBox(candidates=["USD"])
        control = FakeCtrl("Carrier", "Edit")
        fill_autocomplete_field(
            "carrier_code", autocomplete_field(), "USD", root(control), guard(), box.actions()
        )
        for chunk in box.typed_chunks:
            self.assertNotIn("ENTER", chunk)
            self.assertNotIn("~", chunk)  # pywinauto's Enter shorthand

    def test_a_box_with_a_different_existing_value_stops(self):
        box = FakeBox(initial="CAD", candidates=["USD"])
        control = FakeCtrl("Carrier", "Edit")
        with self.assertRaises(FillError):
            fill_autocomplete_field(
                "carrier_code", autocomplete_field(), "USD", root(control), guard(), box.actions()
            )
        self.assertFalse(box.clicked)

    def test_an_existing_value_already_equal_to_ours_is_not_a_stop(self):
        box = FakeBox(initial="USD", candidates=["USD"])
        control = FakeCtrl("Carrier", "Edit")
        result = fill_autocomplete_field(
            "carrier_code", autocomplete_field(), "USD", root(control), guard(), box.actions()
        )
        self.assertEqual(result, "filled")

    def test_read_back_mismatch_stops(self):
        box = FakeBox(candidates=["USD"])
        control = FakeCtrl("Carrier", "Edit")

        # Only the read AFTER selection is forced to mismatch: the initial read
        # (the existing-value check) still sees the normal, empty box, so this
        # test actually exercises the final comparison, not the earlier check
        # for a pre-existing value -- and would fail if that comparison were
        # ever removed, since `selected` proves selection happened first.
        selected = []

        def select_candidate(candidate):
            selected.append(candidate)

        actions = box.actions()
        actions.select_candidate = select_candidate
        actions.read_value = lambda ctrl: "something else" if selected else box.value

        with self.assertRaises(FillError):
            fill_autocomplete_field(
                "carrier_code", autocomplete_field(), "USD", root(control), guard(), actions
            )
        self.assertTrue(selected)

    def test_no_control_found_stops(self):
        box = FakeBox(candidates=["USD"])
        with self.assertRaises(FillError):
            fill_autocomplete_field(
                "carrier_code", autocomplete_field(), "USD", root(), guard(), box.actions()
            )

    def test_ambiguous_control_stops(self):
        box = FakeBox(candidates=["USD"])
        tree = root(FakeCtrl("Carrier", "Edit"), FakeCtrl("Carrier", "Edit"))
        with self.assertRaises(FillError):
            fill_autocomplete_field(
                "carrier_code", autocomplete_field(), "USD", tree, guard(), box.actions()
            )

    def test_not_verified_status_stops(self):
        box = FakeBox(candidates=["USD"])
        control = FakeCtrl("Carrier", "Edit")
        field = {**autocomplete_field(), "status": "structural_candidate"}
        with self.assertRaises(FillError):
            fill_autocomplete_field(
                "carrier_code", field, "USD", root(control), guard(), box.actions()
            )
        self.assertFalse(box.clicked)

    def test_wrong_field_type_stops(self):
        box = FakeBox(candidates=["ABCD1234567"])
        control = FakeCtrl("Bill of Lading", "Edit")
        field = {**autocomplete_field(title="Bill of Lading"), "type": "text"}
        with self.assertRaises(FillError):
            fill_autocomplete_field(
                "bl_number", field, "ABCD1234567", root(control), guard(), box.actions()
            )

    def test_special_characters_are_escaped_when_typed(self):
        box = FakeBox(candidates=["A+B(C)"])
        control = FakeCtrl("Carrier", "Edit")
        fill_autocomplete_field(
            "carrier_code", autocomplete_field(), "A+B(C)", root(control), guard(), box.actions()
        )
        self.assertTrue(any("{" in chunk for chunk in box.typed_chunks))

    def test_typing_happens_in_chunks_with_a_stop_check_between(self):
        box = FakeBox(candidates=["ABCDEFGHIJKLMNOP"])
        control = FakeCtrl("Carrier", "Edit")
        fill_autocomplete_field(
            "carrier_code",
            autocomplete_field(),
            "ABCDEFGHIJKLMNOP",
            root(control),
            guard(),
            box.actions(),
            chunk_size=4,
        )
        self.assertEqual(len(box.typed_chunks), 4)

    def test_esc_mid_typing_stops(self):
        box = FakeBox(candidates=["ABCDEFGHIJKLMNOP"])
        control = FakeCtrl("Carrier", "Edit")
        g = guard()
        real_type_keys = box.actions().type_keys
        calls = []

        def type_keys_then_stop(ctrl, chunk):
            calls.append(chunk)
            real_type_keys(ctrl, chunk)
            if len(calls) == 1:
                g.stop("'esc' was pressed")

        actions = box.actions()
        actions.type_keys = type_keys_then_stop
        with self.assertRaises(StopRun):
            fill_autocomplete_field(
                "carrier_code",
                autocomplete_field(),
                "ABCDEFGHIJKLMNOP",
                root(control),
                g,
                actions,
                chunk_size=4,
            )
        self.assertLess(len(calls), 4)

    def test_waits_for_the_candidate_list_to_appear(self):
        # candidates_ready starts False regardless; type_keys flips it, so the
        # list is only "seen" after typing, not before.
        box = FakeBox(candidates=["USD"])
        control = FakeCtrl("Carrier", "Edit")
        result = fill_autocomplete_field(
            "carrier_code", autocomplete_field(), "USD", root(control), guard(), box.actions()
        )
        self.assertEqual(result, "filled")


class FillAutocompleteFieldsTests(unittest.TestCase):
    def config(self):
        return {
            "meta": {"automation_enabled": True},
            "carrier_code": autocomplete_field(),
        }

    def test_refuses_when_automation_disabled(self):
        config = self.config()
        config["meta"]["automation_enabled"] = False
        box = FakeBox(candidates=["USD"])
        with self.assertRaises(FillError):
            fill_autocomplete_fields(
                config,
                {"carrier_code": "USD"},
                root(FakeCtrl("Carrier", "Edit")),
                guard(),
                lambda name: box.actions(),
            )
        self.assertFalse(box.clicked)

    def test_refuses_when_a_field_is_not_verified(self):
        config = self.config()
        config["carrier_code"]["status"] = "structural_candidate"
        box = FakeBox(candidates=["USD"])
        with self.assertRaises(FillError):
            fill_autocomplete_fields(
                config,
                {"carrier_code": "USD"},
                root(FakeCtrl("Carrier", "Edit")),
                guard(),
                lambda name: box.actions(),
            )
        self.assertFalse(box.clicked)

    def test_fills_every_requested_field(self):
        box = FakeBox(candidates=["USD"])
        result = fill_autocomplete_fields(
            self.config(),
            {"carrier_code": "USD"},
            root(FakeCtrl("Carrier", "Edit")),
            guard(),
            lambda name: box.actions(),
        )
        self.assertEqual(result, {"carrier_code": "filled"})


if __name__ == "__main__":
    unittest.main()
