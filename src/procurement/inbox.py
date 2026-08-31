"""Inbound email over IMAP: fetch replies and extract their text."""

from __future__ import annotations

import email
import imaplib
import io
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.header import decode_header, make_header
from email.message import Message
from email.utils import parsedate_to_datetime, parseaddr
from typing import Iterator, Optional

from .config import IMAPConfig

log = logging.getLogger(__name__)

MAX_ATTACHMENT_CHARS = 20_000
MAX_BODY_CHARS = 40_000
TEXT_EXTENSIONS = {".txt", ".csv", ".tsv", ".md"}


class InboxError(RuntimeError):
    """Raised when the mailbox cannot be read."""


@dataclass
class Attachment:
    filename: str
    content_type: str
    text: str


@dataclass
class IncomingMessage:
    uid: str
    message_id: str
    from_email: str
    from_name: str
    subject: str
    received_at: datetime
    body: str
    in_reply_to: Optional[str] = None
    references: list[str] = field(default_factory=list)
    attachments: list[Attachment] = field(default_factory=list)

    def searchable_text(self) -> str:
        """Subject plus body plus attachment text, for reference matching."""
        parts = [self.subject, self.body]
        parts += [attachment.text for attachment in self.attachments]
        return "\n".join(part for part in parts if part)


def _decode(value: Optional[str]) -> str:
    if not value:
        return ""
    try:
        return str(make_header(decode_header(value)))
    except (UnicodeDecodeError, LookupError, ValueError):
        return value


def _part_text(part: Message) -> str:
    payload = part.get_payload(decode=True)
    if payload is None:
        return ""
    charset = part.get_content_charset() or "utf-8"
    try:
        return payload.decode(charset, errors="replace")
    except LookupError:
        return payload.decode("utf-8", errors="replace")


def _html_to_text(html: str) -> str:
    text = re.sub(r"(?is)<(script|style).*?>.*?</\1>", " ", html)
    text = re.sub(r"(?i)<br\s*/?>", "\n", text)
    text = re.sub(r"(?i)</(p|div|tr|h[1-6])>", "\n", text)
    text = re.sub(r"(?i)</t[dh]>", "\t", text)
    text = re.sub(r"<[^>]+>", " ", text)
    text = (
        text.replace("&nbsp;", " ")
        .replace("&amp;", "&")
        .replace("&lt;", "<")
        .replace("&gt;", ">")
        .replace("&quot;", '"')
        .replace("&#39;", "'")
    )
    text = re.sub(r"[ \t]{2,}", " ", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def extract_attachment_text(filename: str, content_type: str, data: bytes) -> str:
    """Best-effort text extraction from a quote attachment."""
    lowered = filename.lower()
    try:
        if lowered.endswith(".pdf") or content_type == "application/pdf":
            from pypdf import PdfReader

            reader = PdfReader(io.BytesIO(data))
            pages = [page.extract_text() or "" for page in reader.pages[:20]]
            return "\n".join(pages)[:MAX_ATTACHMENT_CHARS]

        if lowered.endswith((".xlsx", ".xlsm")):
            from openpyxl import load_workbook

            workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
            rows_out: list[str] = []
            for sheet in workbook.worksheets:
                rows_out.append(f"# sheet: {sheet.title}")
                for row in sheet.iter_rows(values_only=True):
                    if row is None or all(cell is None for cell in row):
                        continue
                    rows_out.append(
                        "\t".join("" if cell is None else str(cell) for cell in row)
                    )
                    if len("\n".join(rows_out)) > MAX_ATTACHMENT_CHARS:
                        break
            workbook.close()
            return "\n".join(rows_out)[:MAX_ATTACHMENT_CHARS]

        if any(lowered.endswith(ext) for ext in TEXT_EXTENSIONS) or content_type.startswith(
            "text/"
        ):
            return data.decode("utf-8", errors="replace")[:MAX_ATTACHMENT_CHARS]
    except Exception as exc:  # noqa: BLE001 - a bad attachment must not stop the poll
        log.warning("Could not read attachment %s: %s", filename, exc)
        return f"[could not read attachment {filename}: {exc}]"
    return ""


def parse_message(raw: bytes, uid: str) -> IncomingMessage:
    """Turn a raw RFC822 message into an :class:`IncomingMessage`."""
    message = email.message_from_bytes(raw)
    from_name, from_email = parseaddr(_decode(message.get("From")))

    try:
        received_at = parsedate_to_datetime(message.get("Date"))
        if received_at.tzinfo is None:
            received_at = received_at.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        received_at = datetime.now(timezone.utc)

    text_parts: list[str] = []
    html_parts: list[str] = []
    attachments: list[Attachment] = []

    for part in message.walk():
        if part.get_content_maintype() == "multipart":
            continue
        disposition = (part.get_content_disposition() or "").lower()
        filename = _decode(part.get_filename())
        content_type = part.get_content_type()

        if disposition == "attachment" or filename:
            payload = part.get_payload(decode=True) or b""
            text = extract_attachment_text(filename or "attachment", content_type, payload)
            if text:
                attachments.append(
                    Attachment(
                        filename=filename or "attachment",
                        content_type=content_type,
                        text=text,
                    )
                )
            continue

        if content_type == "text/plain":
            text_parts.append(_part_text(part))
        elif content_type == "text/html":
            html_parts.append(_part_text(part))

    body = "\n".join(part for part in text_parts if part.strip())
    if not body.strip() and html_parts:
        body = _html_to_text("\n".join(html_parts))

    references = (message.get("References") or "").split()

    return IncomingMessage(
        uid=uid,
        message_id=(message.get("Message-ID") or f"<generated-{uid}@local>").strip(),
        from_email=from_email.lower(),
        from_name=from_name,
        subject=_decode(message.get("Subject")),
        received_at=received_at,
        body=body[:MAX_BODY_CHARS],
        in_reply_to=(message.get("In-Reply-To") or "").strip() or None,
        references=references,
        attachments=attachments,
    )


class Inbox:
    """Reads unseen replies from an IMAP folder."""

    def __init__(self, config: IMAPConfig):
        self.config = config
        self._conn: Optional[imaplib.IMAP4] = None

    def __enter__(self) -> "Inbox":
        self.connect()
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def connect(self) -> None:
        try:
            if self.config.use_ssl:
                conn: imaplib.IMAP4 = imaplib.IMAP4_SSL(self.config.host, self.config.port)
            else:
                conn = imaplib.IMAP4(self.config.host, self.config.port)
                conn.starttls()
            conn.login(self.config.username, self.config.password)
            status, _ = conn.select(self.config.folder)
            if status != "OK":
                raise InboxError(f"Cannot select IMAP folder {self.config.folder!r}")
        except (imaplib.IMAP4.error, OSError) as exc:
            raise InboxError(f"IMAP connection to {self.config.host} failed: {exc}") from exc
        self._conn = conn

    def close(self) -> None:
        if self._conn is None:
            return
        try:
            self._conn.close()
            self._conn.logout()
        except (imaplib.IMAP4.error, OSError):
            pass
        finally:
            self._conn = None

    def fetch_unseen(self, limit: int = 50) -> Iterator[IncomingMessage]:
        """Yield unseen messages without marking them read.

        Call :meth:`mark_seen` once a message has been handled, so a crash
        mid-processing leaves the message to be picked up again.
        """
        if self._conn is None:
            raise InboxError("Inbox is not connected")
        status, data = self._conn.uid("SEARCH", None, "UNSEEN")
        if status != "OK":
            raise InboxError(f"IMAP search failed: {status}")
        uids = (data[0] or b"").split()[:limit]

        for uid_bytes in uids:
            uid = uid_bytes.decode()
            # BODY.PEEK leaves the \Seen flag alone.
            status, payload = self._conn.uid("FETCH", uid, "(BODY.PEEK[])")
            if status != "OK" or not payload or not isinstance(payload[0], tuple):
                log.warning("Could not fetch message uid=%s", uid)
                continue
            yield parse_message(payload[0][1], uid)

    def mark_seen(self, uid: str) -> None:
        if self._conn is None:
            raise InboxError("Inbox is not connected")
        self._conn.uid("STORE", uid, "+FLAGS", "(\\Seen)")
