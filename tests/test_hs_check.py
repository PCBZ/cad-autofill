"""The HS check (#19) and its tariff table, with a fake Jev: no network, no tokens.

The schedule rows below are a few rows in the layout of CBSA's Customs Tariff spreadsheet,
written by hand; the real file is never read or committed here.
"""

import contextlib
import importlib.util
import io
import json
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

from src.classifier.base import Answer
from src.classifier.hs_check import (
    HsCheckSkipped,
    check_hs_settings,
    check_lines,
    make_hs_checker,
    subheading,
    uses_hs_check,
)
from src.report import generate_report
from src.schema import HsCheck, Line
from src.tariff import (
    TariffError,
    load_tariff,
    read_schedule,
    subheadings_from_rows,
    write_tariff,
)
from test_review import validated

HAVE_EXTRACT = all(importlib.util.find_spec(m) for m in ("crewai", "typesafe_sdk"))
HAVE_OPENPYXL = importlib.util.find_spec("openpyxl") is not None

ROWS = [
    ("73.18", "Screws, bolts, nuts, of iron or steel."),
    ("7318.1", "Threaded articles:"),
    ("7318.15", "Other screws and bolts, whether or not with their nuts or washers"),
    ("7318.15.10", "Of a kind used in machinery"),
    ("7318.15.90", "Other"),
    ("7318.16.00", "Nuts"),  # not split by Canada: no 6-digit row
    ("7318.16.00.00", "Nuts"),
    ("84.06", "Steam turbines and other vapour turbines."),
    ("8406.90.10", "Parts of turbines"),
    ("3402.13.90.2", "Based on carboxylic esters:"),  # a subheading met only here
    ("34.02", "Organic surface-active agents."),
]
TABLE = {
    "3402.13": "Organic surface-active agents.",
    "7318.15": "Screws, bolts, nuts, of iron or steel. - Threaded articles: - Other screws "
    "and bolts, whether or not with their nuts or washers",
    "7318.16": "Screws, bolts, nuts, of iron or steel. - Threaded articles: - Nuts",
    "8406.90": "Steam turbines and other vapour turbines. - Parts of turbines",
}
SETTINGS = {
    "openrouter": {"api_key_env": "OPENROUTER_API_KEY", "base_url": "https://openrouter.ai/api"},
    "models": {"jev": "typesafe/jev-1.14"},
    "hs_check": {"enabled": True, "tariff": "config/tariff/hs6.json"},
    "jev": {"thresholds": {"hs_check": 0.8}},
}


def line(n: int, hs_code: str, description: str = "Hex bolts M8") -> Line:
    return Line(
        line_no=n,
        description=description,
        hs_code=hs_code,
        country_of_origin="CN",
        quantity=1,
        unit="PCS",
        unit_price=1.0,
        amount=1.0,
    )


class FakeClassifier:
    """Answers the HS check from a queue and remembers what it was asked."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls = []

    def hs_check(self, description, hs_code, tariff_text):
        self.calls.append((description, hs_code, tariff_text))
        return self.answers.pop(0)


class SubheadingTests(unittest.TestCase):
    def test_the_first_six_digits_whatever_the_punctuation(self):
        for code in ("7318.15.90", "731815", "7318 15 90 00", "7318.15", " 7318.15.10.00 "):
            self.assertEqual(subheading(code), "7318.15", code)

    def test_fewer_than_six_digits(self):
        for code in ("7318.1", "73", "", "n/a"):
            self.assertIsNone(subheading(code), code)


class TableTests(unittest.TestCase):
    def test_heading_group_and_own_text(self):
        self.assertEqual(subheadings_from_rows(ROWS), TABLE)

    def test_long_text_is_one_line_and_empty_rows_are_skipped(self):
        rows = [("01.01", "Live\nhorses.  "), ("0101.21.00", ""), ("0101.29.00", "Other")]
        self.assertEqual(
            subheadings_from_rows(rows),
            {"0101.21": "Live horses.", "0101.29": "Live horses. - Other"},
        )

    def test_written_and_read_back(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "tariff" / "hs6.json"
            write_tariff(path, TABLE, "https://www.cbsa-asfc.gc.ca/x.xlsx")
            self.assertEqual(load_tariff(path), TABLE)
            data = json.loads(path.read_text())
            self.assertEqual(data["source"], "https://www.cbsa-asfc.gc.ca/x.xlsx")
            self.assertEqual(data["format"], 1)

    def test_an_empty_table_is_not_written(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "hs6.json"
            with self.assertRaisesRegex(TariffError, "no subheadings"):
                write_tariff(path, {}, "src")
            self.assertFalse(path.exists())

    def test_a_missing_table_says_how_to_build_it(self):
        with self.assertRaisesRegex(TariffError, "tools/build_tariff.py"):
            load_tariff(Path("/nonexistent/hs6.json"))

    def test_an_unreadable_table(self):
        cases = {
            "{not json": "cannot read",
            '{"format": 99, "subheadings": {"7318.15": "x"}}': "unknown layout",
            "[]": "unknown layout",
            '{"format": 1, "subheadings": {}}': "no subheadings",
        }
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "hs6.json"
            for text, message in cases.items():
                path.write_text(text)
                with self.assertRaisesRegex(TariffError, message, msg=text):
                    load_tariff(path)


@unittest.skipUnless(HAVE_OPENPYXL, "needs requirements-extract.txt")
class ScheduleFileTests(unittest.TestCase):
    def write_xlsx(self, path: Path, heading: list[str], rows: list[tuple]) -> None:
        import openpyxl

        workbook = openpyxl.Workbook()
        sheet = workbook.active
        sheet.title = "Data"
        sheet.append(heading)
        for row in rows:
            sheet.append(list(row))
        workbook.save(path)

    def test_rows_are_read_by_column_name(self):
        heading = ["TARIFF", "EFF_DATE_DESC", "DESC1", "DESC2", "DESC3", "MFN"]
        rows = [
            ("73.18", "1998-01-01", "Screws, bolts,", "nuts.", None, None),
            ("7318.16.00", "2012-01-01", "Nuts", None, None, "Free"),
            (None, None, None, None, None, None),
        ]
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "schedule.xlsx"
            self.write_xlsx(path, heading, rows)
            self.assertEqual(
                read_schedule(path), [("73.18", "Screws, bolts, nuts. "), ("7318.16.00", "Nuts  ")]
            )

    def test_a_changed_layout_is_refused(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "schedule.xlsx"
            self.write_xlsx(path, ["CODE", "TEXT"], [("73.18", "Screws")])
            with self.assertRaisesRegex(TariffError, "CBSA changed the layout"):
                read_schedule(path)

    def test_a_file_that_is_not_a_spreadsheet(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "schedule.xlsx"
            path.write_text("<html>not found</html>")
            with self.assertRaisesRegex(TariffError, "as a spreadsheet"):
                read_schedule(path)

    def test_the_tool_builds_from_a_file_and_from_a_deleted_download(self):
        from tools import build_tariff

        with tempfile.TemporaryDirectory() as folder:
            xlsx = Path(folder) / "schedule.xlsx"
            self.write_xlsx(xlsx, ["TARIFF", "DESC1", "DESC2", "DESC3"], ROWS)
            output = Path(folder) / "out" / "hs6.json"
            self.assertEqual(build_tariff.build("unused", output, xlsx), len(TABLE))
            self.assertEqual(load_tariff(output), TABLE)

            downloads = []

            def fake_download(url, path):
                downloads.append(path)
                path.write_bytes(xlsx.read_bytes())

            url = "https://www.cbsa-asfc.gc.ca/schedule.xlsx"
            with mock.patch.object(build_tariff, "download", fake_download):
                self.assertEqual(build_tariff.build(url, output), len(TABLE))
            self.assertEqual(json.loads(output.read_text())["source"], url)
            self.assertFalse(downloads[0].exists())  # the download is deleted after use

    def test_the_tool_reads_its_settings_and_reports_failures(self):
        from tools import build_tariff

        with tempfile.TemporaryDirectory() as folder:
            settings = Path(folder) / "settings.toml"
            settings.write_text(
                '[hs_check]\ntariff = "unused.json"\nsource = "https://example.com/x.xlsx"\n'
            )
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                code = build_tariff.main(["--settings", str(settings)])
            self.assertEqual(code, 1)
            self.assertIn("must be on https://www.cbsa-asfc.gc.ca/", err.getvalue())

    def test_the_tool_writes_the_table_named_in_settings(self):
        from tools import build_tariff

        with tempfile.TemporaryDirectory() as folder:
            xlsx = Path(folder) / "schedule.xlsx"
            self.write_xlsx(xlsx, ["TARIFF", "DESC1", "DESC2", "DESC3"], ROWS)
            settings = Path(folder) / "settings.toml"
            output = Path(folder) / "hs6.json"
            settings.write_text(f'[hs_check]\ntariff = "{output.as_posix()}"\nsource = "unused"\n')
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = build_tariff.main(["--settings", str(settings), "--xlsx", str(xlsx)])
            self.assertEqual(code, 0)
            self.assertIn(f"({len(TABLE)} subheadings)", out.getvalue())
            self.assertEqual(load_tariff(output), TABLE)

    def test_the_download_is_saved_to_the_path_given(self):
        from tools import build_tariff

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "schedule.xlsx"
            with mock.patch.object(
                build_tariff.urllib.request, "urlopen", return_value=io.BytesIO(b"xlsx bytes")
            ) as urlopen:
                build_tariff.download("https://www.cbsa-asfc.gc.ca/schedule.xlsx", path)
            self.assertEqual(path.read_bytes(), b"xlsx bytes")
            self.assertEqual(
                urlopen.call_args.kwargs["timeout"], build_tariff.DOWNLOAD_TIMEOUT_SECONDS
            )

    def test_a_failed_download_is_a_tariff_error(self):
        from tools import build_tariff

        url = "https://www.cbsa-asfc.gc.ca/missing.xlsx"
        with (
            mock.patch.object(build_tariff.urllib.request, "urlopen", side_effect=OSError("404")),
            self.assertRaisesRegex(TariffError, "could not download"),
        ):
            build_tariff.download(url, Path("/nonexistent/x.xlsx"))


class CheckLinesTests(unittest.TestCase):
    def check(self, lines, *answers, threshold=0.8):
        classifier = FakeClassifier(*answers)
        return check_lines(lines, classifier, TABLE, threshold), classifier

    def test_jev_answers_at_or_above_the_threshold_stand(self):
        checks, classifier = self.check(
            [line(1, "7318.15.90"), line(2, "7318.16"), line(3, "8406.90.10")],
            Answer("match", 0.95),
            Answer("mismatch", 0.8),
            Answer("cannot_tell", 0.9),
        )
        self.assertEqual(
            checks,
            [
                HsCheck(line_no=1, outcome="match", subheading="7318.15", probability=0.95),
                HsCheck(line_no=2, outcome="mismatch", subheading="7318.16", probability=0.8),
                HsCheck(line_no=3, outcome="cannot_tell", subheading="8406.90", probability=0.9),
            ],
        )
        # Jev reads the code as printed and the tariff text of its first 6 digits.
        self.assertEqual(classifier.calls[0], ("Hex bolts M8", "7318.15.90", TABLE["7318.15"]))

    def test_below_the_threshold_declined_or_unknown_is_not_checked(self):
        checks, _ = self.check(
            [line(1, "7318.15"), line(2, "7318.15"), line(3, "7318.15")],
            Answer("match", 0.79),
            None,
            Answer("maybe", 0.99),
        )
        self.assertEqual(
            [(c.outcome, c.probability) for c in checks],
            [("not_checked", 0.79), ("not_checked", None), ("not_checked", 0.99)],
        )

    def test_codes_decided_without_jev(self):
        checks, classifier = self.check([line(1, "7318"), line(2, "9999.99.00")])
        self.assertEqual(
            checks,
            [
                HsCheck(line_no=1, outcome="code_too_short"),
                HsCheck(line_no=2, outcome="not_in_tariff", subheading="9999.99"),
            ],
        )
        self.assertEqual(classifier.calls, [])


class SettingsTests(unittest.TestCase):
    def test_off_unless_enabled(self):
        self.assertFalse(uses_hs_check({}))
        self.assertFalse(uses_hs_check({"hs_check": {"enabled": False}}))
        self.assertTrue(uses_hs_check(SETTINGS))
        self.assertIsNone(make_hs_checker({}, Path(".")))
        check_hs_settings({})  # nothing to check when off

    def test_bad_values_are_refused(self):
        with self.assertRaisesRegex(ValueError, "true or false"):
            uses_hs_check({"hs_check": {"enabled": "yes"}})
        bad = {**SETTINGS, "jev": {"thresholds": {"hs_check": float("nan")}}}
        with self.assertRaisesRegex(ValueError, r"\[jev.thresholds\] hs_check"):
            check_hs_settings(bad)

    def test_a_missing_table_skips_without_opening_jev(self):
        with tempfile.TemporaryDirectory() as folder:
            checker = make_hs_checker(SETTINGS, Path(folder))
            with (
                mock.patch("src.classifier.jev.open_jev") as open_jev,
                self.assertRaisesRegex(HsCheckSkipped, "tools/build_tariff.py") as caught,
            ):
                checker([line(1, "7318.15")])
            open_jev.assert_not_called()
            self.assertEqual(caught.exception.reason, "no tariff table")

    @unittest.skipUnless(HAVE_EXTRACT, "needs requirements-extract.txt")
    def test_the_checker_reads_the_table_and_asks_jev(self):
        with tempfile.TemporaryDirectory() as folder:
            write_tariff(Path(folder) / "config/tariff/hs6.json", TABLE, "src")
            checker = make_hs_checker(SETTINGS, Path(folder))
            classifier = FakeClassifier(Answer("match", 0.9))
            with mock.patch("src.classifier.jev.open_jev") as open_jev:
                open_jev.return_value.__enter__.return_value = classifier
                checks = checker([line(1, "7318.15")])
            open_jev.assert_called_once_with(SETTINGS)
        self.assertEqual(checks[0].outcome, "match")

    @unittest.skipUnless(HAVE_EXTRACT, "needs requirements-extract.txt")
    def test_a_failed_jev_request_skips_the_whole_check(self):
        from typesafe_sdk import TypeSafeError

        class FailingClassifier:
            def hs_check(self, description, hs_code, tariff_text):
                raise TypeSafeError("connection reset while sending Hex bolts M8")

        with tempfile.TemporaryDirectory() as folder:
            write_tariff(Path(folder) / "config/tariff/hs6.json", TABLE, "src")
            checker = make_hs_checker(SETTINGS, Path(folder))
            with (
                mock.patch("src.classifier.jev.open_jev") as open_jev,
                self.assertRaises(HsCheckSkipped) as caught,
            ):
                open_jev.return_value.__enter__.return_value = FailingClassifier()
                checker([line(1, "7318.15")])
        self.assertEqual(caught.exception.reason, "jev request failed")
        self.assertIn("TypeSafeError", str(caught.exception))
        self.assertNotIn("Hex bolts", str(caught.exception))  # the error's text is not kept

    def test_settings_toml_turns_it_on_with_an_ignored_table_from_cbsa(self):
        with (HERE.parent / "config" / "settings.toml").open("rb") as f:
            settings = tomllib.load(f)
        self.assertTrue(uses_hs_check(settings))
        check_hs_settings(settings)
        self.assertTrue(settings["hs_check"]["source"].startswith("https://www.cbsa-asfc.gc.ca/"))
        self.assertEqual(settings["hs_check"]["tariff"], "config/tariff/hs6.json")
        self.assertIn("config/tariff/", (HERE.parent / ".gitignore").read_text().splitlines())


@unittest.skipUnless(HAVE_EXTRACT, "needs requirements-extract.txt")
class JevHsCheckTests(unittest.TestCase):
    def test_the_question_and_what_jev_reads(self):
        from typing import get_args

        from typesafe_sdk import ChoiceAnswer

        from src.classifier.base import HsMatch
        from src.classifier.jev import HS_CHECK, JevClassifier

        calls = []

        def system_one(state, questions):
            calls.append((state, questions))
            answer = ChoiceAnswer(
                type="choice",
                choice="mismatch",
                confidence=0.9,
                probabilities={"match": 0.05, "mismatch": 0.9, "cannot_tell": 0.05},
            )
            return SimpleNamespace(
                usage=SimpleNamespace(input_tokens=50), choices={"hs_check": answer}
            )

        jev = JevClassifier(SimpleNamespace(system_one=system_one))
        answer = jev.hs_check("Cotton T-shirts", "6109.10.00", "T-shirts, knitted. - Of cotton")
        self.assertEqual(answer, Answer("mismatch", 0.9))
        state, questions = calls[0]
        self.assertEqual(questions, {"hs_check": HS_CHECK})
        self.assertEqual(set(HS_CHECK.criteria), set(get_args(HsMatch)))
        for text in ("Cotton T-shirts", "6109.10.00", "T-shirts, knitted. - Of cotton"):
            self.assertIn(text, state)
        self.assertEqual((jev.requests, jev.input_tokens), (1, 50))

    def test_a_long_description_is_cut_before_the_code_or_the_tariff_text(self):
        from src.classifier.jev import MAX_STATE_BYTES, clip, hs_state

        state = clip(hs_state("bolt " * MAX_STATE_BYTES, "7318.15.90", TABLE["7318.15"]))
        self.assertLessEqual(len(state.encode("utf-8")), MAX_STATE_BYTES)
        self.assertIn("HS code on the invoice: 7318.15.90\n", state)
        self.assertIn(TABLE["7318.15"], state)
        self.assertIn("Goods description on the invoice: bolt bolt", state)


class ReportTests(unittest.TestCase):
    def test_flagged_lines_are_listed_with_the_code_as_printed(self):
        shipment = validated()
        shipment.hs_checks = [
            HsCheck(line_no=1, outcome="match", subheading="7318.15", probability=0.95),
            HsCheck(line_no=2, outcome="mismatch", subheading="7318.16", probability=0.912),
        ]
        report = generate_report("s1", shipment)
        self.assertIn("## HS code check\n\n1 of 2 line(s) fit", report)
        self.assertIn(
            "| 2 | 7318.16.00.10 | 7318.16 | does not fit the tariff text (0.91) |", report
        )
        self.assertNotIn("| 1 |", report)

    def test_each_result_reads_plainly(self):
        shipment = validated()
        shipment.hs_checks = [
            HsCheck(line_no=1, outcome="not_checked", subheading="7318.15"),
            HsCheck(line_no=2, outcome="not_checked", subheading="7318.16", probability=0.5),
            HsCheck(line_no=1, outcome="code_too_short"),
            HsCheck(line_no=2, outcome="not_in_tariff", subheading="7318.16"),
            HsCheck(line_no=1, outcome="cannot_tell", subheading="7318.15", probability=0.85),
        ]
        report = generate_report("s1", shipment)
        for text in (
            "Jev gave no answer |",
            "Jev not sure enough (0.50) |",
            "| (none) | fewer than 6 digits |",
            "first 6 digits not in the Customs Tariff |",
            "description too vague to tell (0.85) |",
        ):
            self.assertIn(text, report)

    def test_all_lines_fitting_is_one_sentence(self):
        shipment = validated()
        shipment.hs_checks = [HsCheck(line_no=1, outcome="match", probability=0.9)]
        report = generate_report("s1", shipment)
        self.assertTrue(
            report.endswith(
                "1 of 1 line(s) fit the Customs Tariff text of their code's first 6 digits.\n"
            )
        )
        self.assertNotIn("| Line |", report)

    def test_no_section_without_a_check(self):
        self.assertNotIn("HS code check", generate_report("s1", validated()))


if __name__ == "__main__":
    unittest.main()
