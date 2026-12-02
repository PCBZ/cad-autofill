"""Offline tests for src.rpa.keystrokes: no pywinauto, no real keypresses."""

import unittest

from src.rpa.keystrokes import chunk_keys, escape_for_type_keys


class EscapeTests(unittest.TestCase):
    def test_plain_text_is_unchanged(self):
        self.assertEqual(escape_for_type_keys("ABCD1234567"), "ABCD1234567")

    def test_each_special_character_is_braced(self):
        self.assertEqual(escape_for_type_keys("+^%~(){}"), "{+}{^}{%}{~}{(}{)}{{}{}}")

    def test_special_characters_mixed_with_plain_text(self):
        self.assertEqual(escape_for_type_keys("A+B(C)"), "A{+}B{(}C{)}")


class ChunkKeysTests(unittest.TestCase):
    def test_plain_text_chunks_by_character_count(self):
        self.assertEqual(
            chunk_keys("ABCDEFGHIJKLMNOP", chunk_size=4), ["ABCD", "EFGH", "IJKL", "MNOP"]
        )

    def test_never_splits_an_escape_token_across_chunks(self):
        escaped = escape_for_type_keys("AAAAAAA)B")  # 11 chars: "AAAAAAA{)}B"
        chunks = chunk_keys(escaped, chunk_size=8)
        self.assertEqual("".join(chunks), escaped)
        for chunk in chunks:
            self.assertEqual(chunk.count("{"), chunk.count("}"))

    def test_empty_text_chunks_to_nothing(self):
        self.assertEqual(chunk_keys("", chunk_size=4), [])


if __name__ == "__main__":
    unittest.main()
