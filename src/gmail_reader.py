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
# Bytes, not characters: most filesystems (including NTFS) cap a filename at 255 bytes,
# and a multi-byte name (CJK, emoji, ...) hits that well under 255 characters. Leaves
# room for ".pdf" and a "-NN" collision suffix.
MAX_NAME_BYTES = 240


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


class GmailState(Strict):
    mailbox: str
    newest_received: dt.datetime | None = None
    messages: dict[str, Processed] = Field(default_factory=dict)

    def since(self) -> dt.datetime | None:
        return self.newest_received - OVERLAP if self.newest_received else None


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

    def flags(self) -> list[str]:
        flags = []
        if not self.pdfs:
            flags.append("no PDF attachment")
        elif len(self.pdfs) != EXPECTED_PDFS:
            flags.append(f"{len(self.pdfs)} PDFs, expected {EXPECTED_PDFS}")
        if self.others:
            flags.append("other attachments not opened: " + ", ".join(self.others))
        return flags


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
        if not name:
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


def _truncate_utf8(text: str, max_bytes: int) -> str:
    """`text`, cut to at most `max_bytes` UTF-8 bytes without splitting a character."""
    data = text.encode("utf-8")
    if len(data) <= max_bytes:
        return text
    data = data[:max_bytes]
    while data:
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            data = data[:-1]
    return ""


def safe_name(name: str, index: int, used: set[str]) -> str:
    """A file name that stays inside the shipment folder, works on Windows, and fits a
    255-byte filesystem filename limit even with multi-byte characters."""
    name = UNSAFE_NAME.sub("_", name.replace("\\", "/").rsplit("/", 1)[-1])
    stem, dot, suffix = name.rpartition(".")
    if not dot or suffix.lower() != "pdf":
        stem = name
    stem = _truncate_utf8(stem.strip(" ."), MAX_NAME_BYTES) or f"attachment-{index}"
    if stem.split(".")[0].upper() in RESERVED_NAMES:
        stem = "_" + stem
    candidate, n = f"{stem}.pdf", 2
    while candidate.lower() in used:
        candidate, n = f"{stem}-{n}.pdf", n + 1
    used.add(candidate.lower())
    return candidate


def decode(data: str) -> bytes:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


def save_shipment(mailbox: Mailbox, found: Found, inbox: Path) -> tuple[Path, list[str]]:
    """Write the folder (via a partial folder, so a failed run leaves no half shipment);
    return it with any flags about the files."""
    final = inbox / found.folder_name
    partial = inbox / f".partial-{found.folder_name}"
    shutil.rmtree(partial, ignore_errors=True)
    partial.mkdir(parents=True)
    flags = []
    used: set[str] = set()
    for index, pdf in enumerate(found.pdfs, start=1):
        data = (
            decode(pdf.data)
            if pdf.data or not pdf.attachment_id
            else mailbox.attachment(found.email.message_id, pdf.attachment_id)
        )
        name = safe_name(pdf.filename, index, used)
        if not data.startswith(b"%PDF"):
            flags.append(f"{name} does not look like a PDF")
        (partial / name).write_bytes(data)
    (partial / "email.json").write_text(
        found.email.model_dump_json(indent=2, by_alias=True), encoding="utf-8"
    )
    partial.replace(final)
    return final, flags


# --- settings --------------------------------------------------------------------

# A real mailbox, label or sender list can be personal or customer-specific, so each may
# be set here instead of committed in config/settings.toml: .env is gitignored. Any of
# these set overrides the matching [gmail] setting.
ENV_MAILBOX = "GMAIL_MAILBOX"
ENV_LABEL = "GMAIL_LABEL"
ENV_ALLOWED_SENDERS = "GMAIL_ALLOWED_SENDERS"  # comma-separated addresses, or "*"


def with_env_overrides(gmail: dict) -> dict:
    """[gmail] from settings.toml, with ENV_MAILBOX/ENV_LABEL/ENV_ALLOWED_SENDERS from the
    environment (.env), when set, taking the place of the matching setting."""
    gmail = dict(gmail)
    if os.environ.get(ENV_MAILBOX):
        gmail["mailbox"] = os.environ[ENV_MAILBOX]
    if os.environ.get(ENV_LABEL):
        gmail["label"] = os.environ[ENV_LABEL]
    if os.environ.get(ENV_ALLOWED_SENDERS) is not None:
        gmail["allowed_senders"] = [
            s.strip() for s in os.environ[ENV_ALLOWED_SENDERS].split(",") if s.strip()
        ]
    return gmail


def mailbox_address(gmail: dict) -> str:
    address = str(gmail.get("mailbox", "")).strip().casefold()
    if address.count("@") != 1 or any(c.isspace() for c in address) or not all(address.split("@")):
        raise FetchSettingsError(
            f"set [gmail] mailbox in config/settings.toml, or {ENV_MAILBOX} in .env, to the "
            "address that receives the shipment emails"
        )
    return address


ANY_SENDER = "*"  # [gmail] allowed_senders = ["*"]: an explicit opt-out of the sender check


def allowed_senders(gmail: dict) -> set[str] | None:
    """The allowed sender addresses, casefolded. `None` means any sender is
    allowed: `allowed_senders = [ANY_SENDER]`, a deliberate, explicit opt-out
    of this check (for a mailbox with many customers whose addresses cannot
    all be listed), relying only on the Gmail label. This is different from
    leaving the list empty, which still means nothing is fetched."""
    senders = gmail.get("allowed_senders", [])
    if not isinstance(senders, list) or not all(isinstance(s, str) for s in senders):
        raise FetchSettingsError(
            f"[gmail] allowed_senders must be a list of addresses (or set {ENV_ALLOWED_SENDERS} "
            "in .env)"
        )
    if senders == [ANY_SENDER]:
        return None
    if ANY_SENDER in senders:
        raise FetchSettingsError(
            f"[gmail] allowed_senders must be either [{ANY_SENDER!r}] alone (any sender) "
            "or a list of specific addresses, not both"
        )
    return {s.strip().casefold() for s in senders if s.strip()}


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
    gmail = with_env_overrides(settings["gmail"])
    now = now or dt.datetime.now(dt.UTC)
    result = FetchResult()
    address = mailbox_address(gmail)
    senders = allowed_senders(gmail)
    if senders is not None and not senders:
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
        allowed = senders is None or item.email.sender in senders
        (found if allowed else skipped).append(item)
    newest = max((f.email.received for f in found + skipped), default=None)

    log = Log(root / gmail.get("log_file", DEFAULT_LOG), now)
    inbox = root / settings["paths"]["inbox"]
    for item in skipped:
        log.write(item, "skipped", reason="sender not in allowed_senders")
        # Recorded too, with no folder: otherwise a skipped message never leaves `new`
        # and can occupy every batch slot forever, starving later allowed messages.
        state.messages[item.email.message_id] = Processed(folder="", fetched=now)
    for item in found:
        folder = inbox / item.folder_name
        if folder.exists():
            flags = ["folder already existed, left as it was"]
        else:
            folder, flags = save_shipment(mailbox, item, inbox)
            result.folders.append(folder)
        flags = item.flags() + flags
        state.messages[item.email.message_id] = Processed(folder=folder.name, fetched=now)
        save_state(state_path, state)
        log.write(item, "fetched", folder=folder.name, flags=flags)
        result.messages.append(
            f"fetched {folder.relative_to(root)} ({len(item.pdfs)} PDF"
            + ("" if len(item.pdfs) == 1 else "s")
            + ")"
            + ("; flagged: " + "; ".join(flags) if flags else "")
        )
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
