"""Document types with Jev (#18), against a fake TypeSafe client: no network, no tokens."""

import importlib.util
import os
import sys
import tomllib
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

HAVE_EXTRACT = all(importlib.util.find_spec(m) for m in ("crewai", "typesafe_sdk"))
JEV = {"thresholds": {"document_type": 0.8}}
OPENROUTER = {"api_key_env": "OPENROUTER_API_KEY", "base_url": "https://openrouter.ai/api"}
MODELS = {"extraction": "openrouter/anthropic/claude-haiku-5.5", "jev": "typesafe/jev-1.14"}
SETTINGS = {
    "openrouter": OPENROUTER,
    "models": MODELS,
    "documents": {"identify_by": "jev"},
    "jev": JEV,
}


def choice(label: str, probability: float):
    from typesafe_sdk import ChoiceAnswer

    rest = (1 - probability) / 3
    probabilities = {k: rest for k in ("bl", "ci", "emf", "other")} | {label: probability}
    return ChoiceAnswer(
        type="choice", choice=label, confidence=probability, probabilities=probabilities
    )


class FakeClient:
    """Answers system_one from a queue of ChoiceAnswers (None: the model declined)."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls = []

    def system_one(self, state, questions):
        self.calls.append((state, questions))
        answer = self.answers.pop(0)
        return SimpleNamespace(
            usage=SimpleNamespace(input_tokens=100),
            choices={} if answer is None else {"document_type": answer},
        )


class FakeClassifier:
    """A Classifier giving a fixed Answer per first-page text."""

    def __init__(self, answers):
        self.answers = answers

    def document_type(self, first_page):
        return self.answers[first_page]


@unittest.skipUnless(HAVE_EXTRACT, "needs requirements-extract.txt")
class JevClassifierTests(unittest.TestCase):
    def test_the_label_and_its_probability(self):
        from src.classifier.base import Answer
        from src.classifier.jev import DOCUMENT_TYPE, JevClassifier

        client = FakeClient(choice("ci", 0.93))
        self.assertEqual(JevClassifier(client).document_type("INVOICE"), Answer("ci", 0.93))
        state, questions = client.calls[0]
        self.assertEqual(state, "INVOICE")
        self.assertEqual(questions, {"document_type": DOCUMENT_TYPE})

    def test_a_declined_question_has_no_answer(self):
        from src.classifier.jev import JevClassifier

        self.assertIsNone(JevClassifier(FakeClient(None)).document_type("?"))

    def test_the_choices_are_the_document_types(self):
        from typing import get_args

        from src.classifier.base import DocumentType
        from src.classifier.jev import DOCUMENT_TYPE

        self.assertEqual(set(DOCUMENT_TYPE.criteria), set(get_args(DocumentType)))

    def test_requests_and_tokens_are_counted(self):
        from src.classifier.jev import JevClassifier

        jev = JevClassifier(FakeClient(choice("bl", 0.9), None))
        jev.document_type("a")
        jev.document_type("b")
        self.assertEqual((jev.requests, jev.input_tokens), (2, 200))

    def test_long_text_is_cut_without_splitting_a_character(self):
        from src.classifier.jev import MAX_STATE_BYTES, clip

        text = "é" * MAX_STATE_BYTES  # two bytes each
        clipped = clip(text)
        self.assertLessEqual(len(clipped.encode("utf-8")), MAX_STATE_BYTES)
        self.assertEqual(clipped, "é" * (MAX_STATE_BYTES // 2))
        self.assertEqual(clip("short"), "short")

    def test_the_client_uses_openrouter_and_the_pinned_model(self):
        from src.classifier import jev

        with (
            mock.patch.dict(os.environ, {"OPENROUTER_API_KEY": "test-key"}),
            mock.patch.object(jev, "TypeSafeClient") as client,
            jev.open_jev({"models": MODELS, "openrouter": OPENROUTER}) as classifier,
        ):
            self.assertIs(classifier.client, client.return_value.__enter__.return_value)
        client.assert_called_once_with(
            api_key="test-key", model="typesafe/jev-1.14", base_url="https://openrouter.ai/api"
        )
        client.return_value.__exit__.assert_called_once()


@unittest.skipUnless(HAVE_EXTRACT, "needs requirements-extract.txt")
class IdentifyWithJevTests(unittest.TestCase):
    def setUp(self):
        from test_extraction_crew import documents

        self.docs = documents()  # a.pdf B/L, b.pdf invoice, c.pdf eManifest
        self.first_pages = [d.pages[0].text for d in self.docs]

    def identify(self, *answers):
        from src.classifier.base import Answer
        from src.crews.extraction.crew import identify_documents

        classifier = FakeClassifier(
            {page: Answer(*a) if a else None for page, a in zip(self.first_pages, answers)}
        )
        by_kind = identify_documents(self.docs, SETTINGS, classifier)
        return {kind: Path(doc.path).name for kind, doc in by_kind.items()}

    def test_each_pdf_gets_the_type_jev_gives(self):
        found = self.identify(("bl", 0.95), ("ci", 0.9), ("emf", 0.8))
        self.assertEqual(found, {"bl": "a.pdf", "ci": "b.pdf", "emf": "c.pdf"})

    def test_jev_overrides_the_title_phrases(self):
        found = self.identify(("ci", 0.95), ("bl", 0.9), ("emf", 0.9))
        self.assertEqual(found, {"ci": "a.pdf", "bl": "b.pdf", "emf": "c.pdf"})

    def test_another_document_is_left_out(self):
        found = self.identify(("bl", 0.95), ("ci", 0.9), ("other", 0.9))
        self.assertEqual(found, {"bl": "a.pdf", "ci": "b.pdf"})

    def test_below_the_threshold_stops_for_a_person(self):
        from src.flow import ExtractionError

        with self.assertRaisesRegex(
            ExtractionError, r"cannot tell what b\.pdf is.*jev\.thresholds"
        ):
            self.identify(("bl", 0.95), ("ci", 0.79), ("emf", 0.9))

    def test_a_declined_question_stops_for_a_person(self):
        from src.flow import ExtractionError

        with self.assertRaisesRegex(ExtractionError, r"cannot tell what c\.pdf is"):
            self.identify(("bl", 0.95), ("ci", 0.9), None)

    def test_two_invoices_stop(self):
        from src.flow import ExtractionError

        with self.assertRaisesRegex(ExtractionError, r"commercial invoice: a\.pdf, b\.pdf"):
            self.identify(("ci", 0.95), ("ci", 0.9), ("emf", 0.9))

    def test_only_other_documents_stop(self):
        from src.flow import ExtractionError

        with self.assertRaisesRegex(ExtractionError, "none of the PDFs could be told apart"):
            self.identify(("other", 0.95), ("other", 0.9), ("other", 0.9))

    def test_jev_is_opened_from_settings_when_none_is_given(self):
        from src.classifier.base import Answer
        from src.crews.extraction import crew

        classifier = FakeClassifier(
            dict(zip(self.first_pages, [Answer("bl", 1.0), Answer("ci", 1.0), Answer("emf", 1.0)]))
        )
        opened = mock.MagicMock()
        opened.return_value.__enter__.return_value = classifier
        with mock.patch.object(crew, "open_jev", opened):
            by_kind = crew.identify_documents(self.docs, SETTINGS)
        opened.assert_called_once_with(SETTINGS)
        self.assertEqual(set(by_kind), {"bl", "ci", "emf"})

    def test_phrases_need_no_model(self):
        from src.crews.extraction import crew

        settings = {**SETTINGS, "documents": {"identify_by": "phrases"}}
        with mock.patch.object(crew, "open_jev") as opened:
            by_kind = crew.identify_documents(self.docs, settings)
        opened.assert_not_called()
        self.assertEqual(set(by_kind), {"bl", "ci", "emf"})


@unittest.skipUnless(HAVE_EXTRACT, "needs requirements-extract.txt")
class IdentifyBySettingTests(unittest.TestCase):
    def test_phrases_by_default(self):
        from src.crews.extraction.crew import uses_jev

        self.assertFalse(uses_jev({}))
        self.assertTrue(uses_jev({"documents": {"identify_by": "jev"}}))

    def test_an_unknown_value_is_refused(self):
        from src.crews.extraction.crew import uses_jev

        with self.assertRaisesRegex(ValueError, "identify_by"):
            uses_jev({"documents": {"identify_by": "keywords"}})

    def test_a_threshold_must_be_above_0_and_at_most_1(self):
        from src.crews.extraction.crew import check_document_settings, document_type_threshold

        def settings(value):
            return {**SETTINGS, "jev": {**JEV, "thresholds": {"document_type": value}}}

        self.assertEqual(document_type_threshold(settings(1)), 1)
        for bad in (float("nan"), 0, -0.5, 1.5, "0.8", True):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "document_type"):
                check_document_settings(settings(bad))
        check_document_settings({"documents": {"identify_by": "phrases"}})  # no [jev] needed

    def test_a_bad_threshold_stops_before_jev_is_asked(self):
        from src.crews.extraction.crew import identify_documents

        classifier = mock.Mock()
        bad = {**SETTINGS, "jev": {**JEV, "thresholds": {"document_type": float("nan")}}}
        with self.assertRaises(ValueError):
            identify_documents([], bad, classifier)
        classifier.document_type.assert_not_called()

    def test_the_fingerprint_covers_the_jev_model_and_threshold(self):
        import tempfile

        from src.crews.extraction.crew import make_fingerprint
        from src.text.pdf_text import PdfText

        with tempfile.TemporaryDirectory() as directory:
            pdf = Path(directory) / "bl.pdf"
            pdf.write_bytes(b"%PDF bl")
            docs = [PdfText(path=str(pdf), pages=[], scanned=False)]
            key = make_fingerprint(SETTINGS)(docs)
            phrases = {**SETTINGS, "documents": {"identify_by": "phrases"}}
            other_model = {**SETTINGS, "models": {**MODELS, "jev": "typesafe/jev-1.13"}}
            other_threshold = {**SETTINGS, "jev": {**JEV, "thresholds": {"document_type": 0.9}}}
            for settings in (phrases, other_model, other_threshold):
                self.assertNotEqual(make_fingerprint(settings)(docs), key)

    def test_settings_toml_uses_jev_with_a_threshold(self):
        with (HERE.parent / "config" / "settings.toml").open("rb") as f:
            settings = tomllib.load(f)
        self.assertEqual(settings["documents"]["identify_by"], "jev")
        self.assertEqual(settings["models"]["jev"], "typesafe/jev-1.14")
        self.assertTrue(0 < settings["jev"]["thresholds"]["document_type"] <= 1)


class OpenRouterKeyTests(unittest.TestCase):
    def test_the_key_comes_from_the_named_variable(self):
        from src import openrouter

        settings = {"openrouter": {"api_key_env": "CAD_TEST_KEY"}}
        with mock.patch.dict(os.environ, {"CAD_TEST_KEY": "test-key"}):
            self.assertEqual(openrouter.api_key(settings), "test-key")
        with mock.patch.dict(os.environ, {"CAD_TEST_KEY": ""}):
            self.assertIsNone(openrouter.api_key(settings))
        self.assertEqual(openrouter.api_key_env(settings), "CAD_TEST_KEY")

    def test_one_base_url_in_the_form_each_client_wants(self):
        from src import openrouter

        settings = {"openrouter": {"base_url": "https://openrouter.ai/api/"}}
        self.assertEqual(openrouter.base_url(settings), "https://openrouter.ai/api")
        self.assertEqual(openrouter.chat_base_url(settings), "https://openrouter.ai/api/v1")
        self.assertTrue(openrouter.uses_openrouter("openrouter/anthropic/claude-haiku-5.5"))
        self.assertFalse(openrouter.uses_openrouter("ollama/llama3"))

    def test_settings_toml_keeps_the_connection_in_openrouter_and_models_in_models(self):
        with (HERE.parent / "config" / "settings.toml").open("rb") as f:
            settings = tomllib.load(f)
        self.assertEqual(settings["openrouter"]["base_url"], "https://openrouter.ai/api")
        self.assertEqual(set(settings["models"]), {"extraction", "jev"})
        self.assertEqual(set(settings["jev"]), {"thresholds"})

    def test_settings_toml_names_the_variable_in_env_example(self):
        with (HERE.parent / "config" / "settings.toml").open("rb") as f:
            name = tomllib.load(f)["openrouter"]["api_key_env"]
        self.assertIn(f"{name}=", (HERE.parent / ".env.example").read_text())


if __name__ == "__main__":
    unittest.main()
