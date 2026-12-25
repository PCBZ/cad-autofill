"""Offline tests for src.rpa.text_fields: fake controls and fake UI actions,
no pywinauto, no Candata, no real keypresses or clicks."""

import re
import unittest

from src.rpa.safety import SafetyGuard, StopRun
from src.rpa.text_fields import (
    FieldActions,
    FillError,
    _chunk_keys,
    escape_for_type_keys,
    fill_header_fields,
    fill_text_field,
    format_value,
    is_zero_default,
    values_match,
)


class FakeCtrl:
    """A fake control: name, control type, children. No geometry needed here;
    text_fields only resolves a field's control and acts on it."""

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


class FakeBox:
    """A fake Edit box: tracks what was clicked/selected/typed, and what
    reading it back returns. type_keys appends unescaped text, like a real
    box accumulating keystrokes after Ctrl+A cleared it."""

    def __init__(self, initial: str = ""):
        self.value = initial
        self.clicked = False
        self.selected = False
        self.typed_chunks: list[str] = []
        self.override_read_back: str | None = None

    def actions(self) -> FieldActions:
        def click_input(ctrl):
            self.clicked = True

        def select_all(ctrl):
            self.selected = True
            self.value = ""

        def type_keys(ctrl, chunk):
            self.typed_chunks.append(chunk)
            self.value += re.sub(r"\{(.)\}", r"\1", chunk)

        def read_value(ctrl):
            return self.override_read_back if self.override_read_back is not None else self.value

        return FieldActions(
            click_input=click_input,
            select_all=select_all,
            type_keys=type_keys,
            read_value=read_value,
        )


def guard(target_pid: int = 1234) -> SafetyGuard:
    # get_foreground_pid is faked so check_focus() never depends on real OS
    # window state (there is no real Candata window in these tests).
    return SafetyGuard(target_pid, get_foreground_pid=lambda: target_pid)


def text_field(title: str = "Bill of Lading") -> dict:
    return {
        "screen": "header",
        "type": "text",
        "status": "verified",
        "locator": {"title": title, "control_type": "Edit"},
    }


def integer_field(title: str = "Count") -> dict:
    return {
        "screen": "cci",
        "type": "integer",
        "status": "verified",
        "locator": {"title": title, "control_type": "Edit"},
    }


def decimal_field(title: str = "Weight") -> dict:
    return {
        "screen": "header",
        "type": "decimal",
        "status": "verified",
        "locator": {"title": title, "control_type": "Edit"},
    }


class EscapeTests(unittest.TestCase):
    def test_plain_text_is_unchanged(self):
        self.assertEqual(escape_for_type_keys("ABCD1234567"), "ABCD1234567")

    def test_each_special_character_is_braced(self):
        self.assertEqual(escape_for_type_keys("+^%~(){}"), "{+}{^}{%}{~}{(}{)}{{}{}}")

    def test_special_characters_mixed_with_plain_text(self):
        self.assertEqual(escape_for_type_keys("A+B(C)"), "A{+}B{(}C{)}")


class ChunkKeysTests(unittest.TestCase):
    def test_never_splits_an_escape_token_across_chunks(self):
        # "AAAAAAA{)}B" is 11 characters; a naive character-count chunk of 8
        # would cut right after the opening brace.
        escaped = escape_for_type_keys("AAAAAAA)B")
        chunks = _chunk_keys(escaped, chunk_size=8)
        self.assertEqual("".join(chunks), escaped)
        for chunk in chunks:
            self.assertEqual(chunk.count("{"), chunk.count("}"))

    def test_plain_text_chunks_by_character_count(self):
        self.assertEqual(
            _chunk_keys("ABCDEFGHIJKLMNOP", chunk_size=4), ["ABCD", "EFGH", "IJKL", "MNOP"]
        )


class FormatValueTests(unittest.TestCase):
    def test_integer(self):
        self.assertEqual(format_value(20, "integer"), "20")

    def test_integer_rounds_a_near_integer_float_instead_of_truncating(self):
        # int(20.9999999) silently drops to 20; round() gives the right count.
        self.assertEqual(format_value(20.9999999, "integer"), "21")
        self.assertEqual(format_value(20.4, "integer"), "20")

    def test_decimal_default_two_places(self):
        self.assertEqual(format_value(1240, "decimal"), "1240.00")
        self.assertEqual(format_value(1240.5, "decimal"), "1240.50")

    def test_decimal_custom_places(self):
        self.assertEqual(format_value(1.2, "decimal", decimals=0), "1")

    def test_text_is_passed_through_as_a_string(self):
        self.assertEqual(format_value("ABCD1234567", "text"), "ABCD1234567")


class ValuesMatchTests(unittest.TestCase):
    def test_text_must_match_exactly(self):
        self.assertTrue(values_match("ABCD1234567", "ABCD1234567", "text"))
        self.assertFalse(values_match("ABCD1234567", "abcd1234567", "text"))

    def test_decimal_ignores_a_thousands_separator(self):
        self.assertTrue(values_match("1240.00", "1,240.00", "decimal"))

    def test_decimal_mismatch_is_not_close(self):
        self.assertFalse(values_match("1240.00", "1250.00", "decimal"))

    def test_non_numeric_read_back_never_matches_a_number_field(self):
        self.assertFalse(values_match("20", "not a number", "integer"))


class IsZeroDefaultTests(unittest.TestCase):
    def test_zero_in_its_different_forms_counts(self):
        for value in ("0", "0.00", "0,00", "0.0", "00", " 0.00 ", "-0"):
            for field_type in ("integer", "decimal"):
                self.assertTrue(is_zero_default(value, field_type), (value, field_type))

    def test_non_zero_and_non_numeric_values_do_not_count(self):
        for value in ("1", "0.01", "1,234", "not a number", ",", ""):
            self.assertFalse(is_zero_default(value, "decimal"), value)
            self.assertFalse(is_zero_default(value, "integer"), value)

    def test_a_zero_in_a_text_field_never_counts(self):
        self.assertFalse(is_zero_default("0", "text"))
        self.assertFalse(is_zero_default("0.00", "text"))


class FillTextFieldTests(unittest.TestCase):
    def test_fills_and_verifies(self):
        box = FakeBox()
        control = FakeCtrl("Bill of Lading", "Edit")
        result = fill_text_field(
            "bl_number", text_field(), "ABCD1234567", root(control), guard(), box.actions()
        )
        self.assertEqual(result, "filled")
        self.assertTrue(box.clicked)
        self.assertTrue(box.selected)
        self.assertEqual(box.value, "ABCD1234567")

    def test_empty_value_is_skipped_and_box_is_untouched(self):
        box = FakeBox(initial="")
        control = FakeCtrl("Bill of Lading", "Edit")
        result = fill_text_field(
            "bl_number", text_field(), "", root(control), guard(), box.actions()
        )
        self.assertEqual(result, "skipped")
        self.assertFalse(box.clicked)

    def test_none_value_is_skipped(self):
        box = FakeBox()
        control = FakeCtrl("Bill of Lading", "Edit")
        result = fill_text_field(
            "bl_number", text_field(), None, root(control), guard(), box.actions()
        )
        self.assertEqual(result, "skipped")

    def test_a_box_with_a_different_existing_value_stops(self):
        box = FakeBox(initial="SOMETHING ELSE")
        control = FakeCtrl("Bill of Lading", "Edit")
        with self.assertRaises(FillError):
            fill_text_field(
                "bl_number", text_field(), "ABCD1234567", root(control), guard(), box.actions()
            )
        self.assertFalse(box.clicked)

    def test_an_existing_value_already_equal_to_ours_is_not_a_stop(self):
        box = FakeBox(initial="ABCD1234567")
        control = FakeCtrl("Bill of Lading", "Edit")
        result = fill_text_field(
            "bl_number", text_field(), "ABCD1234567", root(control), guard(), box.actions()
        )
        self.assertEqual(result, "filled")

    def test_read_back_mismatch_stops(self):
        box = FakeBox()
        box.override_read_back = "something else entirely"
        control = FakeCtrl("Bill of Lading", "Edit")
        with self.assertRaises(FillError):
            fill_text_field(
                "bl_number", text_field(), "ABCD1234567", root(control), guard(), box.actions()
            )

    def test_no_control_found_stops(self):
        box = FakeBox()
        with self.assertRaises(FillError):
            fill_text_field(
                "bl_number", text_field(), "ABCD1234567", root(), guard(), box.actions()
            )

    def test_ambiguous_control_stops(self):
        box = FakeBox()
        tree = root(FakeCtrl("Bill of Lading", "Edit"), FakeCtrl("Bill of Lading", "Edit"))
        with self.assertRaises(FillError):
            fill_text_field("bl_number", text_field(), "ABCD1234567", tree, guard(), box.actions())

    def test_not_verified_status_stops(self):
        box = FakeBox()
        control = FakeCtrl("Bill of Lading", "Edit")
        field = {**text_field(), "status": "observed_candidate"}
        with self.assertRaises(FillError):
            fill_text_field(
                "bl_number", field, "ABCD1234567", root(control), guard(), box.actions()
            )
        self.assertFalse(box.clicked)

    def test_wrong_field_type_stops(self):
        box = FakeBox()
        control = FakeCtrl("Carrier", "Edit")
        field = {**text_field(title="Carrier"), "type": "autocomplete"}
        with self.assertRaises(FillError):
            fill_text_field("carrier_code", field, "ABC", root(control), guard(), box.actions())

    def test_special_characters_are_escaped_when_typed(self):
        box = FakeBox()
        control = FakeCtrl("Bill of Lading", "Edit")
        fill_text_field("bl_number", text_field(), "A+B(C)", root(control), guard(), box.actions())
        self.assertTrue(any("{" in chunk for chunk in box.typed_chunks))
        self.assertEqual(box.value, "A+B(C)")

    def test_typing_happens_in_chunks_with_a_stop_check_between(self):
        box = FakeBox()
        control = FakeCtrl("Bill of Lading", "Edit")
        fill_text_field(
            "bl_number",
            text_field(),
            "ABCDEFGHIJKLMNOP",
            root(control),
            guard(),
            box.actions(),
            chunk_size=4,
        )
        self.assertEqual(len(box.typed_chunks), 4)

    def test_esc_mid_typing_stops(self):
        box = FakeBox()
        control = FakeCtrl("Bill of Lading", "Edit")
        g = guard()

        real_type_keys = box.actions().type_keys
        calls = []

        def type_keys_then_stop(ctrl, chunk):
            calls.append(chunk)
            real_type_keys(ctrl, chunk)
            if len(calls) == 1:
                g.stop("'esc' was pressed")

        actions = FieldActions(
            click_input=lambda c: None,
            select_all=lambda c: None,
            type_keys=type_keys_then_stop,
            read_value=lambda c: box.value,
        )
        with self.assertRaises(StopRun):
            fill_text_field(
                "bl_number",
                text_field(),
                "ABCDEFGHIJKLMNOP",
                root(control),
                g,
                actions,
                chunk_size=4,
            )
        self.assertLess(len(calls), 4)

    def test_integer_field_formats_before_typing(self):
        box = FakeBox()
        control = FakeCtrl("Count", "Edit")
        fill_text_field("packages", integer_field(), 20, root(control), guard(), box.actions())
        self.assertEqual(box.value, "20")

    def test_decimal_field_formats_before_typing(self):
        box = FakeBox()
        control = FakeCtrl("Weight", "Edit")
        fill_text_field(
            "gross_weight", decimal_field(), 1240, root(control), guard(), box.actions()
        )
        self.assertEqual(box.value, "1240.00")

    def test_integer_field_types_over_candatas_zero_default(self):
        # A new CCI starts with a default 0 in Packages; it counts as empty.
        box = FakeBox(initial="0")
        control = FakeCtrl("Count", "Edit")
        result = fill_text_field(
            "packages", integer_field(), 20, root(control), guard(), box.actions()
        )
        self.assertEqual(result, "filled")
        self.assertTrue(box.clicked)
        self.assertEqual(box.value, "20")

    def test_decimal_field_types_over_candatas_zero_default(self):
        # A new entry starts with a default 0.00 in Gross Weight; it counts as empty.
        box = FakeBox(initial="0.00")
        control = FakeCtrl("Weight", "Edit")
        result = fill_text_field(
            "gross_weight", decimal_field(), 1240, root(control), guard(), box.actions()
        )
        self.assertEqual(result, "filled")
        self.assertTrue(box.clicked)
        self.assertEqual(box.value, "1240.00")

    def test_decimal_field_types_over_a_comma_zero_default(self):
        box = FakeBox(initial="0,00")
        control = FakeCtrl("Weight", "Edit")
        result = fill_text_field(
            "gross_weight", decimal_field(), 1240, root(control), guard(), box.actions()
        )
        self.assertEqual(result, "filled")
        self.assertEqual(box.value, "1240.00")

    def test_a_non_zero_existing_decimal_still_stops(self):
        box = FakeBox(initial="12.50")
        control = FakeCtrl("Weight", "Edit")
        with self.assertRaises(FillError):
            fill_text_field(
                "gross_weight", decimal_field(), 1240, root(control), guard(), box.actions()
            )
        self.assertFalse(box.clicked)
        self.assertEqual(box.value, "12.50")

    def test_a_non_zero_existing_integer_still_stops(self):
        box = FakeBox(initial="5")
        control = FakeCtrl("Count", "Edit")
        with self.assertRaises(FillError):
            fill_text_field("packages", integer_field(), 20, root(control), guard(), box.actions())
        self.assertFalse(box.clicked)
        self.assertEqual(box.value, "5")

    def test_a_zero_in_a_text_box_is_still_a_value_that_stops(self):
        box = FakeBox(initial="0")
        control = FakeCtrl("Bill of Lading", "Edit")
        with self.assertRaises(FillError):
            fill_text_field(
                "bl_number", text_field(), "ABCD1234567", root(control), guard(), box.actions()
            )
        self.assertFalse(box.clicked)
        self.assertEqual(box.value, "0")


class FillHeaderFieldsTests(unittest.TestCase):
    def config(self):
        return {
            "meta": {"automation_enabled": True},
            "bl_number": text_field(),
        }

    def test_refuses_when_automation_disabled(self):
        config = self.config()
        config["meta"]["automation_enabled"] = False
        box = FakeBox()
        with self.assertRaises(FillError):
            fill_header_fields(
                config,
                {"bl_number": "ABCD1234567"},
                root(FakeCtrl("Bill of Lading", "Edit")),
                guard(),
                lambda name: box.actions(),
            )
        self.assertFalse(box.clicked)

    def test_refuses_when_a_field_is_not_verified(self):
        config = self.config()
        config["bl_number"]["status"] = "observed_candidate"
        box = FakeBox()
        with self.assertRaises(FillError):
            fill_header_fields(
                config,
                {"bl_number": "ABCD1234567"},
                root(FakeCtrl("Bill of Lading", "Edit")),
                guard(),
                lambda name: box.actions(),
            )
        self.assertFalse(box.clicked)

    def test_fills_every_requested_field(self):
        box = FakeBox()
        result = fill_header_fields(
            self.config(),
            {"bl_number": "ABCD1234567"},
            root(FakeCtrl("Bill of Lading", "Edit")),
            guard(),
            lambda name: box.actions(),
        )
        self.assertEqual(result, {"bl_number": "filled"})


if __name__ == "__main__":
    unittest.main()
