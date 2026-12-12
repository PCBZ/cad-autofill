"""main.py forces the CrewAI switches off, whatever the environment says."""

import importlib
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

EXPECTED = {
    "CREWAI_DISABLE_TELEMETRY": "true",
    "CREWAI_TRACING_ENABLED": "false",
    "CREWAI_DISABLE_VERSION_CHECK": "true",
}


class CrewAiSwitchTests(unittest.TestCase):
    def test_switches_are_the_expected_ones(self):
        import main

        self.assertEqual(main.CREWAI_OFF, EXPECTED)

    def test_import_overrides_what_the_environment_says(self):
        import main

        wrong = {k: "false" if v == "true" else "true" for k, v in EXPECTED.items()}
        with patch.dict(os.environ, wrong):
            importlib.reload(main)
            for name, value in EXPECTED.items():
                self.assertEqual(os.environ[name], value, name)

    def test_otel_sdk_is_not_disabled(self):
        # The run trace uses the OpenTelemetry SDK, which does nothing when this is "true".
        import main

        with patch.dict(os.environ, {"OTEL_SDK_DISABLED": "true"}):
            importlib.reload(main)
            self.assertNotIn("OTEL_SDK_DISABLED", os.environ)

    def test_env_example_lists_every_switch(self):
        text = (Path(__file__).resolve().parent.parent / ".env.example").read_text()
        for name, value in EXPECTED.items():
            self.assertIn(f"{name}={value}", text)
        self.assertNotIn("OTEL_SDK_DISABLED", text)


class FreshFlagTests(unittest.TestCase):
    """`extract --fresh` reaches extract(); fill has no such flag."""

    def run_main(self, argv):
        import main

        with (
            patch.object(main, "load_settings", return_value={}),
            patch.object(main, "extract", return_value=0) as extract,
        ):
            self.assertEqual(main.main(argv), 0)
        return extract

    def test_fresh_is_passed_to_extract(self):
        folder = Path(__file__).resolve().parent
        extract = self.run_main(["extract", str(folder), "--fresh"])
        extract.assert_called_once_with({}, folder, fresh=True)

    def test_extract_is_not_fresh_by_default(self):
        folder = Path(__file__).resolve().parent
        extract = self.run_main(["extract", str(folder)])
        extract.assert_called_once_with({}, folder, fresh=False)

    def test_fill_rejects_fresh(self):
        import main

        with patch("sys.stderr"), self.assertRaises(SystemExit) as raised:
            main.parse_args(["fill", str(Path(__file__).resolve().parent), "--fresh"])
        self.assertEqual(raised.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
