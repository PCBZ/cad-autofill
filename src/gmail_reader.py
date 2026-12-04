"""`main.py fetch`: new emails under the Gmail label -> inbox/<YYYYMMDD>-<message id>/.

One email is one shipment: its PDFs and email.json (no body). Read-only access;
processed message IDs in output/gmail_state.json, so no message is fetched twice.
Gmail sits behind `Mailbox`, so tests use a fake.
"""

import base64
import datetime as dt
import json
import os
import re
import shutil
from collections.abc import Callable
from dataclasses import dataclass, field
from email.utils import parseaddr
from pathlib import Path
from typing import Protocol

from pydantic import Field

from src.schema import Email, Strict

SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
# Look back this far past the newest message already seen: Gmail's `after:` is by
# message date, and a message can arrive under the label later than its date.
OVERLAP = dt.timedelta(days=1)
PAGE_SIZE = 500  # Gmail's largest page for messages.list
MAX_MESSAGES = 100  # upper bound for [gmail] max_messages; a day brings far fewer
DEFAULT_LOG = "output/fetch_log.jsonl"
EXPECTED_PDFS = 3  # B/L, commercial invoice, EMF
# Characters Windows refuses in a file name, plus control characters.
UNSAFE_NAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
RESERVED_NAMES = {"CON", "PRN", "AUX", "NUL"} | {
    f"{p}{n}" for p in ("COM", "LPT") for n in range(1, 10)
}
MAX_NAME = 120


class FetchSettingsError(Exception):
    """[gmail] in settings.toml, the OAuth client or the saved token is not usable."""


class GmailError(Exception):
    """Gmail refused a request, the sign-in failed, or the label does not exist."""


class Mailbox(Protocol):
    def label_id(self, name: str) -> str | None: ...
    def list_ids(self, label_id: str, query: str) -> list[str]:
        """Every message ID under the label matching `query`, newest first."""
        ...

    def message(self, message_id: str) -> dict:
        """users.messages.get with format=full."""
        ...

    def attachment(self, message_id: str, attachment_id: str) -> bytes: ...


OpenMailbox = Callable[[dict, Path, str], Mailbox]


class SearchFilter(Protocol):
    """Narrows the Gmail search under the label. Implement it in its own module, naming
    SearchFilter as the base class (as NoFilter does), and pass it to run_fetch; do not
    edit run_fetch. It only narrows: run_fetch adds the since-date itself, and still
    checks every email's sender and PDFs."""

    def terms(self) -> str:
        """Gmail search terms, e.g. 'has:attachment filename:pdf'; '' for none."""
        ...


class NoFilter(SearchFilter):
    """The default: every email under the label after the since-date."""

    def terms(self) -> str:
        return ""


NO_FILTER = NoFilter()  # stateless, so one shared instance is a safe default


def search_query(since: dt.datetime | None, terms: str) -> str:
    """The `q` for messages.list: the since-date, then the filter's terms."""
    parts = [f"after:{int(since.timestamp())}"] if since else []
    if terms.strip():
        parts.append(f"({terms.strip()})")
    return " ".join(parts)


# --- state ------------------------------------------------------------------------


class Processed(Strict):
    folder: str
    fetched: dt.datetime
    thread_id: str | None = None  # None in a state file written before merge_by_thread


class GmailState(Strict):
    mailbox: str
    newest_received: dt.datetime | None = None
    messages: dict[str, Processed] = Field(default_factory=dict)

    def since(self) -> dt.datetime | None:
        return self.newest_received - OVERLAP if self.newest_received else None

    def thread_folder(self, thread_id: str) -> str | None:
        """The folder the thread's latest fetched email went to, if any."""
        folders = [p.folder for p in self.messages.values() if p.thread_id == thread_id]
        return folders[-1] if folders else None


def load_state(path: Path, mailbox: str) -> GmailState:
    if not path.exists():
        return GmailState(mailbox=mailbox)
    try:
        state = GmailState.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise FetchSettingsError(f"{path} cannot be read: {e}") from e
    if state.mailbox != mailbox:
        raise FetchSettingsError(
            f"{path} belongs to another mailbox than [gmail] mailbox in settings.toml; "
            "move it away to start that mailbox from scratch"
        )
    return state


def save_state(path: Path, state: GmailState) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(state.model_dump_json(indent=2), encoding="utf-8")
    temporary.replace(path)


# --- one message --------------------------------------------------------------------


@dataclass
class Attachment:
    filename: str
    size: int
    attachment_id: str = ""
    data: str = ""  # base64url, when Gmail sent the body inline


@dataclass
class Found:
    email: Email
    pdfs: list[Attachment]
    others: list[str]  # names of attachments that are not PDFs (not saved)

    @property
    def folder_name(self) -> str:
        return f"{self.email.received:%Y%m%d}-{self.email.message_id}"


def file_flags(pdfs: int, others: list[str]) -> list[str]:
    """Flags about a shipment's files: its PDF count and attachments not opened."""
    flags = []
    if not pdfs:
        flags.append("no PDF attachment")
    elif pdfs != EXPECTED_PDFS:
        flags.append(f"{pdfs} PDFs, expected {EXPECTED_PDFS}")
    if others:
        flags.append("other attachments not opened: " + ", ".join(others))
    return flags


def pdf_count(folder: Path) -> int:
    return sum(1 for p in folder.iterdir() if p.suffix.lower() == ".pdf")


def group_by_thread(found: list[Found]) -> list[list[Found]]:
    """The emails of each thread together, threads in order of their oldest email."""
    groups: dict[str, list[Found]] = {}
    for item in found:
        groups.setdefault(item.email.thread_id, []).append(item)
    return list(groups.values())


def parse_message(message: dict) -> Found:
    payload = message.get("payload", {})
    headers = {h["name"].lower(): h["value"] for h in payload.get("headers", [])}
    received = dt.datetime.fromtimestamp(int(message["internalDate"]) / 1000, tz=dt.UTC)
    email = Email(
        message_id=message["id"],
        thread_id=message.get("threadId", message["id"]),
        sender=parseaddr(headers.get("from", ""))[1].casefold(),
        subject=headers.get("subject", ""),
        received=received,
    )
    pdfs, others = [], []
    for part in _parts(payload):
        name = part.get("filename", "")
        body = part.get("body", {})
        if not name or not (body.get("attachmentId") or body.get("data")):
            continue  # the text or HTML body, not an attachment
        if name.lower().endswith(".pdf") or part.get("mimeType") == "application/pdf":
            pdfs.append(
                Attachment(
                    name, body.get("size", 0), body.get("attachmentId", ""), body.get("data", "")
                )
            )
        else:
            others.append(name)
    return Found(email, pdfs, others)


def _parts(part: dict):
    yield part
    for child in part.get("parts", []):
        yield from _parts(child)


def safe_name(name: str, index: int, used: set[str]) -> str:
    """A file name that stays inside the shipment folder and works on Windows."""
    name = UNSAFE_NAME.sub("_", name.replace("\\", "/").rsplit("/", 1)[-1])
    stem, dot, suffix = name.rpartition(".")
    if not dot or suffix.lower() != "pdf":
        stem = name
    stem = stem.strip(" .")[:MAX_NAME] or f"attachment-{index}"
    if stem.split(".")[0].upper() in RESERVED_NAMES:
        stem = "_" + stem
    candidate, n = f"{stem}.pdf", 2
    while candidate.lower() in used:
        candidate, n = f"{stem}-{n}.pdf", n + 1
    used.add(candidate.lower())
    return candidate


def decode(data: str) -> bytes:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


def save_shipment(
    mailbox: Mailbox, items: list[Found], inbox: Path, existing: Path | None = None
) -> tuple[Path, list[str]]:
    """Write a shipment folder for `items` (one email, or a thread's emails), or add their
    PDFs to the `existing` folder; return it with any flags about the files.

    The folder is built under a partial name and swapped in at the end, so a failed run
    leaves the old folder or none, never half of one."""
    final = existing or inbox / items[0].folder_name
    partial = inbox / f".partial-{final.name}"
    shutil.rmtree(partial, ignore_errors=True)
    if existing:
        shutil.copytree(existing, partial)
        email = Email.model_validate_json((partial / "email.json").read_text(encoding="utf-8"))
        message_ids = email.message_ids or [email.message_id]
    else:
        partial.mkdir(parents=True)
        email, message_ids = items[0].email, []
    flags = []
    used = {p.name.lower() for p in partial.iterdir()}
    index = pdf_count(partial)
    for item in items:
        for pdf in item.pdfs:
            index += 1
            data = (
                decode(pdf.data)
                if pdf.data
                else mailbox.attachment(item.email.message_id, pdf.attachment_id)
            )
            name = safe_name(pdf.filename, index, used)
            if not data.startswith(b"%PDF"):
                flags.append(f"{name} does not look like a PDF")
            (partial / name).write_bytes(data)
        message_ids.append(item.email.message_id)
    email = email.model_copy(update={"message_ids": message_ids})
    (partial / "email.json").write_text(
        email.model_dump_json(indent=2, by_alias=True), encoding="utf-8"
    )
    if existing:
        old = inbox / f".old-{final.name}"
        shutil.rmtree(old, ignore_errors=True)
        final.replace(old)
        partial.replace(final)
        shutil.rmtree(old)
    else:
        partial.replace(final)
    return final, flags


@dataclass
class Placed:
    folder: Path
    flags: list[str]
    added: int | None  # PDFs added to an existing folder; None for a new folder
    saved: bool  # False when an unknown folder of that name was already there


def place_shipment(
    mailbox: Mailbox,
    group: list[Found],
    state: GmailState,
    inbox: Path,
    output: Path,
    *,
    merge: bool,
) -> Placed:
    """Save one email, or a thread's new emails, where they belong: added to the thread's
    folder while it is not extracted yet, otherwise in a new folder."""
    flags = []
    others = [name for item in group for name in item.others]
    target = state.thread_folder(group[0].email.thread_id) if merge else None
    existing = inbox / target if target and (inbox / target).is_dir() else None
    if existing and (output / existing.name).exists():
        flags.append(f"follow-up to {existing.name}, which was already extracted; a person decides")
        existing = None
    if existing:
        folder, problems = save_shipment(mailbox, group, inbox, existing)
        added = sum(len(item.pdfs) for item in group)
    else:
        folder, added = inbox / group[0].folder_name, None
        if folder.exists():
            problems = ["folder already existed, left as it was"]
            return Placed(
                folder, file_flags(pdf_count(folder), others) + flags + problems, None, False
            )
        folder, problems = save_shipment(mailbox, group, inbox)
    return Placed(folder, file_flags(pdf_count(folder), others) + flags + problems, added, True)


# --- settings --------------------------------------------------------------------


def mailbox_address(gmail: dict) -> str:
    address = str(gmail.get("mailbox", "")).strip().casefold()
    if address.count("@") != 1 or any(c.isspace() for c in address) or not all(address.split("@")):
        raise FetchSettingsError(
            "set [gmail] mailbox in config/settings.toml to the address that receives "
            "the shipment emails"
        )
    return address


def allowed_senders(gmail: dict) -> set[str]:
    senders = gmail.get("allowed_senders", [])
    if not isinstance(senders, list) or not all(isinstance(s, str) for s in senders):
        raise FetchSettingsError("[gmail] allowed_senders must be a list of addresses")
    return {s.strip().casefold() for s in senders if s.strip()}


def merge_by_thread(gmail: dict) -> bool:
    merge = gmail.get("merge_by_thread", False)
    if not isinstance(merge, bool):
        raise FetchSettingsError("[gmail] merge_by_thread must be true or false")
    return merge


def max_messages(gmail: dict) -> int:
    limit = gmail.get("max_messages", 20)
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= MAX_MESSAGES:
        raise FetchSettingsError(
            f"[gmail] max_messages must be a whole number from 1 to {MAX_MESSAGES}"
        )
    return limit


# --- the real mailbox -------------------------------------------------------------


class GmailApi:
    """Mailbox over the Gmail API (google-api-python-client)."""

    def __init__(self, service):
        self._users = service.users()

    def address(self) -> str:
        return self._call(self._users.getProfile(userId="me")).get("emailAddress", "")

    def label_id(self, name: str) -> str | None:
        labels = self._call(self._users.labels().list(userId="me")).get("labels", [])
        return next((label["id"] for label in labels if label.get("name") == name), None)

    def list_ids(self, label_id: str, query: str) -> list[str]:
        ids, page = [], None
        while True:
            response = self._call(
                self._users.messages().list(
                    userId="me",
                    labelIds=[label_id],
                    q=query or None,
                    pageToken=page,
                    maxResults=PAGE_SIZE,
                )
            )
            ids += [m["id"] for m in response.get("messages", [])]
            page = response.get("nextPageToken")
            if not page:
                return ids

    def message(self, message_id: str) -> dict:
        return self._call(self._users.messages().get(userId="me", id=message_id, format="full"))

    def attachment(self, message_id: str, attachment_id: str) -> bytes:
        body = self._call(
            self._users.messages()
            .attachments()
            .get(userId="me", messageId=message_id, id=attachment_id)
        )
        return decode(body["data"])

    @staticmethod
    def _call(request) -> dict:
        from googleapiclient.errors import HttpError

        try:
            return request.execute()
        except HttpError as e:
            # The error body can quote the request; report the status only.
            raise GmailError(f"Gmail refused a request (HTTP {e.resp.status})") from e
        except OSError as e:
            raise GmailError(f"cannot reach Gmail ({type(e).__name__})") from e


def open_gmail(settings: dict, root: Path, address: str) -> GmailApi:
    """Sign in (saved token, refreshed if needed, else a browser sign-in) and check the
    token is for `address`. The token is bound to that mailbox when saved."""
    from google.auth.exceptions import GoogleAuthError, RefreshError
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow
    from googleapiclient.discovery import build

    gmail = settings["gmail"]
    client = root / gmail["client_file"]
    token = root / gmail["token_file"]
    if not client.is_file():
        raise FetchSettingsError(
            f"OAuth client file not found: {client} (a Desktop app OAuth client JSON; see README, "
            "Gmail API)"
        )
    creds = None
    if token.is_file():
        try:
            cached = json.loads(token.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            raise FetchSettingsError(f"{token} cannot be read; delete it to sign in again") from e
        scopes = cached.get("scopes") if isinstance(cached, dict) else None
        if isinstance(scopes, str):
            scopes = scopes.split()
        if (
            not isinstance(cached, dict)
            or cached.get("verified_email") != address
            or not isinstance(scopes, list)
            or set(scopes) != {SCOPE}
        ):
            raise FetchSettingsError(
                f"{token} is for another mailbox or scope; delete it and run fetch again to sign in"
            )
        creds = Credentials.from_authorized_user_info(cached)
    try:
        if creds and creds.expired and creds.refresh_token:
            try:
                creds.refresh(Request())
            except RefreshError:
                creds = None  # revoked, or a Testing-mode token past its 7 days: sign in again
        if not creds or not creds.valid:
            flow = InstalledAppFlow.from_client_secrets_file(str(client), scopes=[SCOPE])
            creds = flow.run_local_server(port=0, open_browser=True)
    except (GoogleAuthError, ValueError) as e:
        raise GmailError(f"Gmail sign-in failed ({type(e).__name__})") from e
    granted = creds.granted_scopes
    if granted is not None and set(granted) != {SCOPE}:
        raise GmailError("Google granted other access than gmail.readonly; the token was not saved")
    api = GmailApi(build("gmail", "v1", credentials=creds, cache_discovery=False))
    if api.address().strip().casefold() != address:
        raise GmailError(
            "signed in to another mailbox than [gmail] mailbox in settings.toml; the token was not saved"
        )
    saved = json.loads(creds.to_json())
    saved["verified_email"] = address
    token.parent.mkdir(parents=True, exist_ok=True)
    token.write_text(json.dumps(saved), encoding="utf-8")
    try:
        os.chmod(token, 0o600)  # owner only; no effect on Windows, where secrets/ is per user
    except OSError:
        pass
    return api


# --- the fetch command ------------------------------------------------------------


@dataclass
class FetchResult:
    messages: list[str] = field(default_factory=list)
    folders: list[Path] = field(default_factory=list)


class Log:
    """output/fetch_log.jsonl: one line per message fetched or skipped (no subjects)."""

    def __init__(self, path: Path, now: dt.datetime):
        self.path = path
        self.now = now

    def write(self, item: Found, action: str, **details) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        record = {
            "at": self.now.isoformat(),
            "message_id": item.email.message_id,
            "sender": item.email.sender,
            "received": item.email.received.isoformat(),
            "action": action,
            **details,
        }
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")


def run_fetch(
    settings: dict,
    root: Path,
    *,
    open_mailbox: OpenMailbox = open_gmail,
    search_filter: SearchFilter = NO_FILTER,
    now: dt.datetime | None = None,
) -> FetchResult:
    """Fetch new shipment emails; paths in settings are relative to `root`."""
    gmail = settings["gmail"]
    now = now or dt.datetime.now(dt.UTC)
    result = FetchResult()
    merge = merge_by_thread(gmail)
    address = mailbox_address(gmail)
    senders = allowed_senders(gmail)
    if not senders:
        result.messages.append(
            "allowed_senders in config/settings.toml is empty, so nothing is fetched"
        )
        return result
    limit = max_messages(gmail)
    state_path = root / gmail["state_file"]
    state = load_state(state_path, address)
    since = state.since()

    mailbox = open_mailbox(settings, root, address)
    label = mailbox.label_id(gmail["label"])
    if label is None:
        raise GmailError(f"label {gmail['label']!r} does not exist in the mailbox")
    query = search_query(since, search_filter.terms())
    new = [i for i in mailbox.list_ids(label, query) if i not in state.messages]
    batch = new[-limit:]  # newest first: take the oldest, the rest wait for the next run
    left = len(new) - len(batch)
    found, skipped = [], []
    for message_id in reversed(batch):
        item = parse_message(mailbox.message(message_id))
        (found if item.email.sender in senders else skipped).append(item)
    newest = max((f.email.received for f in found + skipped), default=None)

    log = Log(root / gmail.get("log_file", DEFAULT_LOG), now)
    inbox = root / settings["paths"]["inbox"]
    output = root / settings["paths"]["output"]
    for item in skipped:
        log.write(item, "skipped", reason="sender not in allowed_senders")
    groups = group_by_thread(found) if merge else [[item] for item in found]
    for group in groups:
        placed = place_shipment(mailbox, group, state, inbox, output, merge=merge)
        folder, flags, added = placed.folder, placed.flags, placed.added
        if placed.saved:
            result.folders.append(folder)
        for item in group:
            state.messages[item.email.message_id] = Processed(
                folder=folder.name, fetched=now, thread_id=item.email.thread_id
            )
            log.write(item, "fetched", folder=folder.name, flags=flags)
        save_state(state_path, state)
        count = pdf_count(folder)
        summary = f"{count} PDF" + ("" if count == 1 else "s")
        if added is None:
            line = f"fetched {folder.relative_to(root)} ({summary})"
        else:
            line = f"added {added} PDF(s) to {folder.relative_to(root)} ({summary} now)"
        result.messages.append(line + ("; flagged: " + "; ".join(flags) if flags else ""))
    if left == 0 and newest and (state.newest_received is None or newest > state.newest_received):
        state.newest_received = newest
    save_state(state_path, state)

    if skipped:
        result.messages.append(
            f"skipped {len(skipped)} email(s) from senders not in allowed_senders; "
            f"see {log.path.relative_to(root)}"
        )
    if left:
        result.messages.append(f"{left} more new email(s) than max_messages; run fetch again")
    if not found:
        result.messages.append("no new shipment emails")
    for folder in result.folders:
        result.messages.append(f"next: python main.py extract {folder.relative_to(root)}")
    return result
