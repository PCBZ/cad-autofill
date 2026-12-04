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


def message(
    message_id,
    *,
    sender=SENDER,
    day=20,
    attachments=("bl.pdf", "ci.pdf", "emf.pdf"),
    thread=None,
):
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
        "threadId": thread or f"t-{message_id}",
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
                "merge_by_thread": False,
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
        self.assertEqual(sorted(self.state()["messages"]), ["a1", "b2"])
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

    def test_settings_errors(self):
        self.settings["gmail"]["mailbox"] = ""
        with self.assertRaisesRegex(FetchSettingsError, "set \\[gmail\\] mailbox"):
            self.fetch(FakeMailbox([]))
        self.settings["gmail"]["mailbox"] = MAILBOX
        for bad in (0, 101):
            self.settings["gmail"]["max_messages"] = bad
            with self.assertRaisesRegex(FetchSettingsError, "max_messages"):
                self.fetch(FakeMailbox([]))
        self.settings["gmail"]["max_messages"] = 5
        self.settings["gmail"]["merge_by_thread"] = "yes"
        with self.assertRaisesRegex(FetchSettingsError, "merge_by_thread"):
            self.fetch(FakeMailbox([]))

    def test_missing_label_is_a_gmail_error(self):
        with self.assertRaisesRegex(GmailError, "label 'CAD/Incoming' does not exist"):
            self.fetch(FakeMailbox([message("a1")], label="Other"))

    def test_state_of_another_mailbox_is_refused(self):
        self.fetch(FakeMailbox([message("a1")]))
        self.settings["gmail"]["mailbox"] = "other@broker.example"
        with self.assertRaisesRegex(FetchSettingsError, "another mailbox"):
            self.fetch(FakeMailbox([message("a1")]))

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


class MergeByThreadTests(FetchTests):
    """merge_by_thread = true: a thread's emails become one shipment. Inherits every
    FetchTests test, so one-email shipments are also checked with merging on."""

    def setUp(self):
        super().setUp()
        self.settings["gmail"]["merge_by_thread"] = True

    def folder(self, name):
        return self.root / "inbox" / name

    def pdfs(self, name):
        return sorted(p.name for p in self.folder(name).glob("*.pdf"))

    def email(self, name):
        return json.loads((self.folder(name) / "email.json").read_text())

    def test_a_thread_in_one_run_is_one_folder(self):
        mailbox = FakeMailbox(
            [
                message("a1", day=20, attachments=("bl.pdf", "ci.pdf"), thread="t1"),
                message("b2", day=21, attachments=("emf.pdf",), thread="t1"),
                message("c3", day=21),
            ]
        )
        result = self.fetch(mailbox)
        self.assertEqual(
            sorted(p.name for p in (self.root / "inbox").iterdir()),
            ["20261120-a1", "20261121-c3"],
        )
        self.assertEqual(self.pdfs("20261120-a1"), ["bl.pdf", "ci.pdf", "emf.pdf"])
        self.assertEqual(self.email("20261120-a1")["message_ids"], ["a1", "b2"])
        self.assertEqual(self.email("20261120-a1")["message_id"], "a1")
        self.assertEqual(self.email("20261121-c3")["message_ids"], ["c3"])
        text = "\n".join(result.messages)
        self.assertIn(f"fetched {Path('inbox', '20261120-a1')} (3 PDFs)", text)
        self.assertNotIn("expected 3", text)
        messages = self.state()["messages"]
        self.assertEqual(messages["b2"]["folder"], "20261120-a1")
        self.assertEqual(messages["b2"]["thread_id"], "t1")
        self.assertEqual([r["folder"] for r in self.log()], ["20261120-a1"] * 2 + ["20261121-c3"])

        again = self.fetch(mailbox)
        self.assertEqual(len(list((self.root / "inbox").iterdir())), 2)
        self.assertIn("no new shipment emails", again.messages)

    def test_a_later_email_is_added_before_extract_and_a_follow_up_after(self):
        mailbox = FakeMailbox(
            [message("a1", day=20, attachments=("bl.pdf", "ci.pdf"), thread="t1")]
        )
        first = self.fetch(mailbox)
        self.assertIn("2 PDFs, expected 3", "\n".join(first.messages))

        # the second email arrives before anyone runs extract: added to the folder
        mailbox.messages["b2"] = message("b2", day=21, attachments=("ci.pdf",), thread="t1")
        second = self.fetch(mailbox)
        self.assertEqual(self.pdfs("20261120-a1"), ["bl.pdf", "ci-2.pdf", "ci.pdf"])
        self.assertEqual(self.email("20261120-a1")["message_ids"], ["a1", "b2"])
        self.assertEqual(second.folders, [self.folder("20261120-a1")])
        self.assertIn(
            f"added 1 PDF(s) to {Path('inbox', '20261120-a1')} (3 PDFs now)",
            "\n".join(second.messages),
        )
        self.assertEqual(sorted(p.name for p in (self.root / "inbox").iterdir()), ["20261120-a1"])

        # extract has run: a third email leaves the shipment alone and gets its own folder
        (self.root / "output" / "20261120-a1").mkdir(parents=True)
        mailbox.messages["c3"] = message("c3", day=22, attachments=("emf.pdf",), thread="t1")
        third = self.fetch(mailbox)
        self.assertEqual(self.pdfs("20261120-a1"), ["bl.pdf", "ci-2.pdf", "ci.pdf"])
        self.assertEqual(self.email("20261120-a1")["message_ids"], ["a1", "b2"])
        self.assertEqual(self.pdfs("20261122-c3"), ["emf.pdf"])
        self.assertIn(
            "follow-up to 20261120-a1, which was already extracted; a person decides",
            "\n".join(third.messages),
        )
        self.assertEqual(self.log()[-1]["folder"], "20261122-c3")

        # a fourth email in the thread joins the follow-up, which is not extracted yet
        mailbox.messages["d4"] = message("d4", day=23, attachments=("bl.pdf",), thread="t1")
        self.fetch(mailbox)
        self.assertEqual(self.email("20261122-c3")["message_ids"], ["c3", "d4"])
        self.assertFalse(list((self.root / "inbox").glob(".*")))  # no partial or old folders

    def test_an_older_email_json_without_message_ids(self):
        mailbox = FakeMailbox([message("a1", day=20, attachments=("bl.pdf",), thread="t1")])
        self.fetch(mailbox)
        path = self.folder("20261120-a1") / "email.json"
        record = json.loads(path.read_text())
        del record["message_ids"]
        path.write_text(json.dumps(record))
        mailbox.messages["b2"] = message("b2", day=21, attachments=("ci.pdf",), thread="t1")
        self.fetch(mailbox)
        self.assertEqual(self.email("20261120-a1")["message_ids"], ["a1", "b2"])

    def test_without_merge_a_thread_stays_one_folder_per_email(self):
        self.settings["gmail"]["merge_by_thread"] = False
        mailbox = FakeMailbox(
            [message("a1", day=20, thread="t1"), message("b2", day=21, thread="t1")]
        )
        self.fetch(mailbox)
        self.assertEqual(
            sorted(p.name for p in (self.root / "inbox").iterdir()),
            ["20261120-a1", "20261121-b2"],
        )
        self.assertEqual(self.email("20261121-b2")["message_ids"], ["b2"])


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
