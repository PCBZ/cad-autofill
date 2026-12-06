"""src/gmail_reader.py and `main.py fetch`, with a fake mailbox: no Gmail, no network."""

import base64
import contextlib
import datetime as dt
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import main
from src import gmail_reader
from src.gmail_reader import FetchSettingsError, GmailError, run_fetch, search_query
from src.schema import Email

MAILBOX = "cad@broker.example"
SENDER = "docs@client.example"
PDF = b"%PDF-1.7 fake"
NOW = dt.datetime(2026, 12, 2, 18, 0, tzinfo=dt.UTC)


def ms(day: int, hour: int = 9) -> str:
    return str(int(dt.datetime(2026, 11, day, hour, tzinfo=dt.UTC).timestamp() * 1000))


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def message(message_id, *, sender=SENDER, day=20, attachments=("bl.pdf", "ci.pdf", "emf.pdf")):
    """A users.messages.get(format=full) answer. Odd attachments come inline, even ones
    by attachment ID, as Gmail does for small and large bodies."""
    parts = [{"mimeType": "text/plain", "filename": "", "body": {"size": 5, "data": b64(b"hello")}}]
    for n, name in enumerate(attachments):
        mime = "application/pdf" if name.lower().endswith(".pdf") else "application/zip"
        body = {"size": 2048}
        if n % 2:
            body["data"] = b64(PDF)
        else:
            body["attachmentId"] = f"{message_id}-att{n}"
        parts.append({"mimeType": mime, "filename": name, "body": body})
    return {
        "id": message_id,
        "threadId": f"t-{message_id}",
        "internalDate": ms(day),
        "payload": {
            "mimeType": "multipart/mixed",
            "headers": [
                {"name": "From", "value": f"Client Docs <{sender.upper()}>"},
                {"name": "Subject", "value": f"Shipment {message_id}"},
            ],
            "parts": parts,
        },
    }


class FakeMailbox:
    def __init__(self, messages, label="CAD/Incoming"):
        self.messages = {m["id"]: m for m in messages}
        self.label = label
        self.queries = []

    def label_id(self, name):
        return "Label_1" if name == self.label else None

    def list_ids(self, label_id, query):
        self.queries.append(query)
        newest_first = sorted(self.messages.values(), key=lambda m: -int(m["internalDate"]))
        return [m["id"] for m in newest_first]

    def message(self, message_id):
        return self.messages[message_id]

    def attachment(self, message_id, attachment_id):
        assert attachment_id.startswith(message_id)
        return PDF


class FetchTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.settings = {
            "gmail": {
                "mailbox": MAILBOX,
                "label": "CAD/Incoming",
                "allowed_senders": [SENDER],
                "max_messages": 20,
                "client_file": "secrets/gmail_client.json",
                "token_file": "secrets/gmail_token.json",
                "state_file": "output/gmail_state.json",
                "log_file": "output/fetch_log.jsonl",
            },
            "paths": {"inbox": "inbox", "output": "output"},
        }
        self.opened = 0

    def fetch(self, mailbox):
        def open_mailbox(settings, root, address):
            self.opened += 1
            self.assertEqual(address, MAILBOX)
            return mailbox

        # fetch never waits for a person: there is no prompt to answer.
        with mock.patch("builtins.input", side_effect=AssertionError("fetch asked a question")):
            return run_fetch(self.settings, self.root, open_mailbox=open_mailbox, now=NOW)

    def state(self):
        return json.loads((self.root / "output" / "gmail_state.json").read_text())

    def log(self):
        path = self.root / "output" / "fetch_log.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()]

    def test_first_run_writes_one_folder_per_allowed_email(self):
        mailbox = FakeMailbox(
            [message("a1", day=20), message("b2", day=21), message("c3", sender="spam@x.example")]
        )
        result = self.fetch(mailbox)
        folders = sorted(p.name for p in (self.root / "inbox").iterdir())
        self.assertEqual(folders, ["20261120-a1", "20261121-b2"])
        folder = self.root / "inbox" / "20261120-a1"
        self.assertEqual(
            sorted(p.name for p in folder.iterdir()), ["bl.pdf", "ci.pdf", "email.json", "emf.pdf"]
        )
        self.assertEqual((folder / "ci.pdf").read_bytes(), PDF)
        self.assertEqual((folder / "bl.pdf").read_bytes(), PDF)
        email = Email.model_validate_json((folder / "email.json").read_text())
        self.assertEqual((email.message_id, email.thread_id, email.sender), ("a1", "t-a1", SENDER))
        self.assertEqual(email.received, dt.datetime(2026, 11, 20, 9, tzinfo=dt.UTC))
        self.assertNotIn("hello", (folder / "email.json").read_text())  # no body
        self.assertEqual(mailbox.queries, [""])  # first run: no since-date
        # c3 (skipped, wrong sender) is recorded too, with no folder: otherwise it would
        # never leave `new` and could occupy every batch slot forever.
        self.assertEqual(sorted(self.state()["messages"]), ["a1", "b2", "c3"])
        self.assertEqual(self.state()["messages"]["c3"]["folder"], "")
        self.assertEqual(self.state()["newest_received"], "2026-11-21T09:00:00Z")
        actions = sorted((r["message_id"], r["action"]) for r in self.log())
        self.assertEqual(actions, [("a1", "fetched"), ("b2", "fetched"), ("c3", "skipped")])
        self.assertTrue(all("subject" not in r for r in self.log()))
        folder_a1 = Path("inbox", "20261120-a1")  # printed with the platform's separator
        self.assertIn(f"next: python main.py extract {folder_a1}", result.messages)
        self.assertIn("skipped 1 email(s)", "\n".join(result.messages))

    def test_second_run_creates_nothing_new_and_searches_from_the_newest(self):
        mailbox = FakeMailbox([message("a1", day=20), message("b2", day=21)])
        self.fetch(mailbox)
        result = self.fetch(mailbox)
        self.assertEqual(len(list((self.root / "inbox").iterdir())), 2)
        since = dt.datetime(2026, 11, 20, 9, tzinfo=dt.UTC)  # newest minus one day
        self.assertEqual(mailbox.queries[-1], f"after:{int(since.timestamp())}")
        self.assertEqual(result.messages, ["no new shipment emails"])

    def test_empty_allowed_senders_fetches_nothing(self):
        self.settings["gmail"]["allowed_senders"] = []
        result = self.fetch(FakeMailbox([message("a1")]))
        self.assertIn("nothing is fetched", result.messages[0])
        self.assertEqual(self.opened, 0)

    def test_wildcard_allowed_senders_fetches_from_any_sender(self):
        # ["*"] is an explicit opt-out of the sender check (e.g. a mailbox with
        # too many customer addresses to list), not the same as leaving the
        # list empty, which still fetches nothing.
        self.settings["gmail"]["allowed_senders"] = ["*"]
        mailbox = FakeMailbox([message("a1", sender="anyone@elsewhere.example")])
        result = self.fetch(mailbox)
        folders = sorted(p.name for p in (self.root / "inbox").iterdir())
        self.assertEqual(folders, ["20261120-a1"])
        self.assertNotIn("skipped", "\n".join(result.messages))

    def test_wildcard_mixed_with_addresses_is_rejected(self):
        self.settings["gmail"]["allowed_senders"] = ["*", SENDER]
        with self.assertRaisesRegex(FetchSettingsError, "allowed_senders must be"):
            self.fetch(FakeMailbox([message("a1")]))

    def test_allowed_senders_that_are_not_a_list_of_addresses_are_rejected(self):
        for bad in ("docs@client.example", [SENDER, 5]):
            self.settings["gmail"]["allowed_senders"] = bad
            with self.assertRaisesRegex(FetchSettingsError, "allowed_senders must be a list"):
                self.fetch(FakeMailbox([message("a1")]))

    def test_settings_errors(self):
        self.settings["gmail"]["mailbox"] = ""
        with self.assertRaisesRegex(FetchSettingsError, "set \\[gmail\\] mailbox"):
            self.fetch(FakeMailbox([]))
        self.settings["gmail"]["mailbox"] = MAILBOX
        for bad in (0, 101):
            self.settings["gmail"]["max_messages"] = bad
            with self.assertRaisesRegex(FetchSettingsError, "max_messages"):
                self.fetch(FakeMailbox([]))

    def test_missing_label_is_a_gmail_error(self):
        with self.assertRaisesRegex(GmailError, "label 'CAD/Incoming' does not exist"):
            self.fetch(FakeMailbox([message("a1")], label="Other"))

    def test_env_label_overrides_the_settings_label(self):
        # GMAIL_LABEL in .env takes the place of [gmail] label, for a label name that
        # should not be committed in config/settings.toml.
        with mock.patch.dict("os.environ", {"GMAIL_LABEL": "Other"}):
            result = self.fetch(FakeMailbox([message("a1")], label="Other"))
        self.assertIn("fetched", "\n".join(result.messages))

    def test_env_allowed_senders_overrides_the_settings_list(self):
        self.settings["gmail"]["allowed_senders"] = [SENDER]  # would otherwise allow it
        with mock.patch.dict("os.environ", {"GMAIL_ALLOWED_SENDERS": "someone-else@x.example"}):
            result = self.fetch(FakeMailbox([message("a1", sender=SENDER)]))
        self.assertIn("skipped 1 email(s)", "\n".join(result.messages))

    def test_state_of_another_mailbox_is_refused(self):
        self.fetch(FakeMailbox([message("a1")]))
        self.settings["gmail"]["mailbox"] = "other@broker.example"
        with self.assertRaisesRegex(FetchSettingsError, "another mailbox"):
            self.fetch(FakeMailbox([message("a1")]))

    def test_unreadable_state_file_is_a_settings_error(self):
        state = self.root / "output" / "gmail_state.json"
        state.parent.mkdir(parents=True)
        state.write_text("{not json")
        with self.assertRaisesRegex(FetchSettingsError, "gmail_state.json cannot be read"):
            self.fetch(FakeMailbox([message("a1")]))
        self.assertFalse((self.root / "inbox").exists())  # nothing fetched

    def test_unusual_emails_are_saved_and_flagged(self):
        mailbox = FakeMailbox(
            [
                message("a1", attachments=()),
                message("b2", attachments=("bl.pdf", "ci.pdf")),
                message("c3", attachments=("bl.pdf", "docs.zip", "ci.pdf", "emf.pdf")),
            ]
        )
        result = self.fetch(mailbox)
        text = "\n".join(result.messages)
        self.assertIn(
            f"fetched {Path('inbox', '20261120-a1')} (0 PDFs); flagged: no PDF attachment", text
        )
        self.assertIn("2 PDFs, expected 3", text)
        self.assertIn("other attachments not opened: docs.zip", text)
        self.assertFalse((self.root / "inbox" / "20261120-c3" / "docs.zip").exists())
        flags = {r["message_id"]: r["flags"] for r in self.log()}
        self.assertEqual(flags["a1"], ["no PDF attachment"])

    def test_zero_byte_pdf_attachment_is_flagged_not_dropped(self):
        # A zero-byte PDF can arrive as a named part with empty data and no attachmentId;
        # it must still be saved (and flagged), not silently skipped as if it were the
        # text/HTML body.
        msg = message("a1", attachments=("bl.pdf", "ci.pdf", "emf.pdf"))
        for part in msg["payload"]["parts"]:
            if part.get("filename") == "emf.pdf":
                part["body"] = {"size": 0}
        result = self.fetch(FakeMailbox([msg]))
        folder = self.root / "inbox" / "20261120-a1"
        self.assertTrue((folder / "emf.pdf").exists())
        self.assertEqual((folder / "emf.pdf").read_bytes(), b"")
        self.assertIn("emf.pdf does not look like a PDF", "\n".join(result.messages))

    def test_skipped_senders_do_not_block_later_allowed_messages(self):
        # Without persisting skipped messages too, two skipped messages at the front of
        # every batch would occupy both max_messages slots forever, and the allowed
        # message behind them would never be reached.
        self.settings["gmail"]["max_messages"] = 2
        mailbox = FakeMailbox(
            [
                message("s1", day=20, sender="spam@x.example"),
                message("s2", day=21, sender="spam@x.example"),
                message("a3", day=22, sender=SENDER),
            ]
        )
        self.fetch(mailbox)
        self.assertFalse((self.root / "inbox").exists())
        result = self.fetch(mailbox)
        folders = sorted(p.name for p in (self.root / "inbox").iterdir())
        self.assertEqual(folders, ["20261122-a3"])
        self.assertIn("fetched", "\n".join(result.messages))

    def test_a_file_that_is_not_a_pdf_is_flagged(self):
        mailbox = FakeMailbox([message("a1", attachments=("bl.pdf", "ci.pdf", "emf.pdf"))])
        mailbox.attachment = lambda message_id, attachment_id: b"<html>"
        result = self.fetch(mailbox)
        self.assertIn("bl.pdf does not look like a PDF", "\n".join(result.messages))

    def test_search_filter_narrows_the_search_but_not_the_checks(self):
        class PdfOnly:
            def terms(self):
                return " has:attachment filename:pdf "

        mailbox = FakeMailbox([message("a1", day=20), message("c3", sender="spam@x.example")])
        with mock.patch("builtins.input", side_effect=AssertionError("fetch asked a question")):
            run_fetch(
                self.settings,
                self.root,
                open_mailbox=lambda *_: mailbox,
                search_filter=PdfOnly(),
                now=NOW,
            )
        self.assertEqual(mailbox.queries, ["(has:attachment filename:pdf)"])
        # the search matched both, but the sender check still drops c3
        self.assertEqual([p.name for p in (self.root / "inbox").iterdir()], ["20261120-a1"])
        # the since-date is added by run_fetch, not by the filter
        since = NOW - dt.timedelta(days=1)
        self.assertEqual(
            search_query(since, "from:a@x.example OR from:b@x.example"),
            f"after:{int(since.timestamp())} (from:a@x.example OR from:b@x.example)",
        )
        self.assertEqual(search_query(since, ""), f"after:{int(since.timestamp())}")

    def test_max_messages_takes_the_oldest_and_keeps_the_window(self):
        self.settings["gmail"]["max_messages"] = 2
        mailbox = FakeMailbox([message("a1", day=20), message("b2", day=21), message("c3", day=22)])
        result = self.fetch(mailbox)
        self.assertEqual(sorted(self.state()["messages"]), ["a1", "b2"])
        self.assertIsNone(self.state().get("newest_received"))
        self.assertIn("1 more new email(s) than max_messages", "\n".join(result.messages))
        self.fetch(mailbox)
        self.assertEqual(sorted(self.state()["messages"]), ["a1", "b2", "c3"])
        self.assertEqual(self.state()["newest_received"], "2026-11-22T09:00:00Z")

    def test_an_existing_folder_is_left_alone(self):
        folder = self.root / "inbox" / "20261120-a1"
        folder.mkdir(parents=True)
        (folder / "note.txt").write_text("mine")
        result = self.fetch(FakeMailbox([message("a1")]))
        self.assertEqual([p.name for p in folder.iterdir()], ["note.txt"])
        self.assertIn("folder already existed", "\n".join(result.messages))
        self.assertIn("a1", self.state()["messages"])

    def test_a_failed_download_leaves_no_half_folder(self):
        mailbox = FakeMailbox([message("a1")])

        def broken(message_id, attachment_id):
            raise GmailError("Gmail refused a request (HTTP 500)")

        mailbox.attachment = broken
        with self.assertRaises(GmailError):
            self.fetch(mailbox)
        self.assertFalse((self.root / "inbox" / "20261120-a1").exists())
        mailbox.attachment = FakeMailbox.attachment.__get__(mailbox)
        self.fetch(mailbox)
        self.assertEqual(sorted(p.name for p in (self.root / "inbox").iterdir()), ["20261120-a1"])


class EnvOverrideTests(unittest.TestCase):
    def gmail(self):
        return {"mailbox": MAILBOX, "label": "CAD/Incoming", "allowed_senders": [SENDER]}

    def test_no_env_vars_leaves_settings_unchanged(self):
        with mock.patch.dict("os.environ", {}, clear=True):
            self.assertEqual(gmail_reader.with_env_overrides(self.gmail()), self.gmail())

    def test_each_var_overrides_its_setting(self):
        env = {
            "GMAIL_MAILBOX": "other@example.com",
            "GMAIL_LABEL": "Other label",
            "GMAIL_ALLOWED_SENDERS": "a@x.example, b@x.example",
        }
        with mock.patch.dict("os.environ", env):
            result = gmail_reader.with_env_overrides(self.gmail())
        self.assertEqual(result["mailbox"], "other@example.com")
        self.assertEqual(result["label"], "Other label")
        self.assertEqual(result["allowed_senders"], ["a@x.example", "b@x.example"])

    def test_wildcard_through_env(self):
        with mock.patch.dict("os.environ", {"GMAIL_ALLOWED_SENDERS": "*"}):
            result = gmail_reader.with_env_overrides(self.gmail())
        self.assertEqual(result["allowed_senders"], ["*"])

    def test_original_dict_is_not_mutated(self):
        gmail = self.gmail()
        with mock.patch.dict("os.environ", {"GMAIL_MAILBOX": "other@example.com"}):
            gmail_reader.with_env_overrides(gmail)
        self.assertEqual(gmail["mailbox"], MAILBOX)


class SafeNameTests(unittest.TestCase):
    def name(self, raw, used=None):
        return gmail_reader.safe_name(raw, 1, set() if used is None else used)

    def test_names_stay_in_the_folder_and_work_on_windows(self):
        self.assertEqual(self.name("../../evil.pdf"), "evil.pdf")
        self.assertEqual(self.name("..\\..\\evil.PDF"), "evil.pdf")
        self.assertEqual(self.name("in:v<o>ice?.pdf"), "in_v_o_ice_.pdf")
        self.assertEqual(self.name("CON.pdf"), "_CON.pdf")
        self.assertEqual(self.name("invoice"), "invoice.pdf")
        self.assertEqual(self.name(" .pdf"), "attachment-1.pdf")
        used = set()
        self.assertEqual([self.name("a.pdf", used), self.name("A.pdf", used)], ["a.pdf", "A-2.pdf"])

    def test_long_multibyte_name_fits_a_255_byte_filesystem_limit(self):
        # Character-count truncation alone can still exceed a 255-byte filename limit
        # once a name is made of multi-byte characters (CJK, emoji, ...).
        result = self.name("票" * 200 + ".pdf")
        self.assertLessEqual(len(result.encode("utf-8")), 255)
        self.assertTrue(result.endswith(".pdf"))


class MainFetchTests(unittest.TestCase):
    def run_main(self, side_effect):
        stderr = io.StringIO()
        with (
            mock.patch("src.gmail_reader.run_fetch", side_effect=side_effect),
            contextlib.redirect_stderr(stderr),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            return main.main(["fetch"]), stderr.getvalue()

    def test_exit_codes(self):
        self.assertEqual(
            self.run_main(FetchSettingsError("set [gmail] mailbox"))[0], main.EXIT_SETTINGS
        )
        code, err = self.run_main(GmailError("Gmail refused a request (HTTP 403)"))
        self.assertEqual(
            (code, err.strip()), (main.EXIT_GMAIL, "Gmail refused a request (HTTP 403)")
        )
        self.assertEqual(self.run_main([gmail_reader.FetchResult(messages=["done"])])[0], 0)


class OpenGmailTests(unittest.TestCase):
    """open_gmail with Google's OAuth and API mocked."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / "secrets").mkdir()
        (self.root / "secrets" / "client.json").write_text("{}")
        self.token = self.root / "secrets" / "token.json"
        self.settings = {
            "gmail": {"client_file": "secrets/client.json", "token_file": "secrets/token.json"}
        }
        self.creds = mock.Mock(valid=True, expired=False, granted_scopes=None)
        self.creds.to_json.return_value = json.dumps(
            {"token": "fake", "scopes": [gmail_reader.SCOPE]}
        )
        flow = mock.Mock()
        flow.run_local_server.return_value = self.creds
        self.flow = self.enterContext(
            mock.patch(
                "google_auth_oauthlib.flow.InstalledAppFlow.from_client_secrets_file",
                return_value=flow,
            )
        )
        self.service = mock.Mock()
        self.enterContext(mock.patch("googleapiclient.discovery.build", return_value=self.service))
        self.profile("CAD@broker.example")

    def profile(self, address):
        self.service.users.return_value.getProfile.return_value.execute.return_value = {
            "emailAddress": address
        }

    def test_first_sign_in_saves_a_token_bound_to_the_mailbox(self):
        gmail_reader.open_gmail(self.settings, self.root, MAILBOX)
        self.flow.assert_called_once_with(
            str(self.root / "secrets" / "client.json"), scopes=[gmail_reader.SCOPE]
        )
        self.assertEqual(json.loads(self.token.read_text())["verified_email"], MAILBOX)

    def test_another_mailbox_is_refused_and_no_token_saved(self):
        self.profile("someone@else.example")
        with self.assertRaisesRegex(GmailError, "another mailbox"):
            gmail_reader.open_gmail(self.settings, self.root, MAILBOX)
        self.assertFalse(self.token.exists())

    def test_wider_granted_scope_is_refused(self):
        self.creds.granted_scopes = [gmail_reader.SCOPE, "https://mail.google.com/"]
        with self.assertRaisesRegex(GmailError, "other access"):
            gmail_reader.open_gmail(self.settings, self.root, MAILBOX)
        self.assertFalse(self.token.exists())

    def test_saved_token_of_another_mailbox_or_scope_is_refused(self):
        for cached in [
            {"verified_email": "other@x.example", "scopes": [gmail_reader.SCOPE]},
            {"verified_email": MAILBOX, "scopes": ["https://www.googleapis.com/auth/gmail.modify"]},
        ]:
            self.token.write_text(json.dumps(cached))
            with self.assertRaisesRegex(FetchSettingsError, "another mailbox or scope"):
                gmail_reader.open_gmail(self.settings, self.root, MAILBOX)
        self.flow.assert_not_called()

    def test_missing_client_file(self):
        (self.root / "secrets" / "client.json").unlink()
        with self.assertRaisesRegex(FetchSettingsError, "OAuth client file not found"):
            gmail_reader.open_gmail(self.settings, self.root, MAILBOX)


if __name__ == "__main__":
    unittest.main()
