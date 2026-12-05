"""src/fingerprint.py: what changes the extract fingerprint, and how it is saved."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.fingerprint import (
    extract_fingerprint,
    save_extract_fingerprint,
    saved_extract_fingerprint,
    write_atomic,
)

MODEL = "openrouter/anthropic/claude-haiku-5.5"


class ExtractFingerprintTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.config = self.root / "config"
        self.config.mkdir()
        (self.config / "tasks.yaml").write_text("bl: read the B/L\n")
        (self.config / "agents.yaml").write_text("bl: a reader\n")
        self.pdfs = []
        for name in ("bl", "ci", "emf"):
            path = self.root / f"{name}.pdf"
            path.write_bytes(f"%PDF {name}".encode())
            self.pdfs.append(path)

    def key(self, pdfs=None, model=MODEL) -> str:
        return extract_fingerprint(pdfs or self.pdfs, self.config, model)

    def test_same_inputs_same_fingerprint(self):
        self.assertEqual(self.key(), self.key())
        self.assertEqual(len(self.key()), 64)

    def test_file_names_and_order_do_not_matter(self):
        renamed = []
        for i, pdf in enumerate(reversed(self.pdfs)):
            copy = self.root / f"attachment-{i}.pdf"
            copy.write_bytes(pdf.read_bytes())
            renamed.append(copy)
        self.assertEqual(self.key(renamed), self.key())

    def test_a_changed_pdf_changes_it(self):
        before = self.key()
        self.pdfs[1].write_bytes(b"%PDF amended invoice")
        self.assertNotEqual(self.key(), before)

    def test_a_missing_pdf_changes_it(self):
        self.assertNotEqual(self.key(self.pdfs[:2]), self.key())

    def test_a_changed_prompt_changes_it(self):
        before = self.key()
        (self.config / "tasks.yaml").write_text("bl: read the B/L carefully\n")
        self.assertNotEqual(self.key(), before)

    def test_a_new_prompt_file_changes_it(self):
        before = self.key()
        (self.config / "documents.toml").write_text("[bl]\n")
        self.assertNotEqual(self.key(), before)

    def test_another_model_changes_it(self):
        self.assertNotEqual(self.key(model="openrouter/openai/gpt-5"), self.key())


class SavedFingerprintTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.out = Path(directory.name)

    def test_round_trip(self):
        self.assertIsNone(saved_extract_fingerprint(self.out))
        save_extract_fingerprint(self.out, "abc")
        self.assertEqual(saved_extract_fingerprint(self.out), "abc")

    def test_other_keys_are_kept(self):
        (self.out / "fingerprint.json").write_text(json.dumps({"bytes": "b1", "extract": "old"}))
        save_extract_fingerprint(self.out, "new")
        saved = json.loads((self.out / "fingerprint.json").read_text())
        self.assertEqual(saved, {"bytes": "b1", "extract": "new"})

    def test_unreadable_file_counts_as_none(self):
        for text in ("not json", "[1, 2]", '{"extract": 5}'):
            (self.out / "fingerprint.json").write_text(text)
            self.assertIsNone(saved_extract_fingerprint(self.out))
        save_extract_fingerprint(self.out, "abc")  # and is replaced, not an error
        self.assertEqual(saved_extract_fingerprint(self.out), "abc")

    def test_write_atomic_leaves_no_temporary_file(self):
        write_atomic(self.out / "a.json", "{}")
        write_atomic(self.out / "a.json", '{"x": 1}')
        self.assertEqual([p.name for p in self.out.iterdir()], ["a.json"])
        self.assertEqual((self.out / "a.json").read_text(), '{"x": 1}')


if __name__ == "__main__":
    unittest.main()
