"""src/fingerprint.py: what changes the extract fingerprint, and the atomic write."""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.fingerprint import extract_fingerprint, write_atomic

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


class WriteAtomicTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.out = Path(directory.name)

    def test_leaves_no_temporary_file(self):
        write_atomic(self.out / "a.json", "{}")
        write_atomic(self.out / "a.json", '{"x": 1}')
        self.assertEqual([p.name for p in self.out.iterdir()], ["a.json"])
        self.assertEqual((self.out / "a.json").read_text(), '{"x": 1}')

    def test_a_failed_write_keeps_the_old_file_whole(self):
        """Interrupted before the rename: the old content survives, the temporary file goes."""
        path = self.out / "a.json"
        write_atomic(path, '{"old": true}')
        with (
            mock.patch("src.fingerprint.os.replace", side_effect=KeyboardInterrupt),
            self.assertRaises(KeyboardInterrupt),
        ):
            write_atomic(path, '{"new": true}')
        self.assertEqual(path.read_text(), '{"old": true}')
        self.assertEqual([p.name for p in self.out.iterdir()], ["a.json"])


if __name__ == "__main__":
    unittest.main()
