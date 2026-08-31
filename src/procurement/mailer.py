"""Outbound email over SMTP."""

from __future__ import annotations

import logging
import mimetypes
import smtplib
import ssl
from dataclasses import dataclass
from email.message import EmailMessage
from pathlib import Path
from email.utils import formataddr, formatdate, make_msgid
from typing import Optional

from .config import SMTPConfig

log = logging.getLogger(__name__)


class MailError(RuntimeError):
    """Raised when an outbound message cannot be sent."""


@dataclass
class SentMessage:
    to: str
    subject: str
    message_id: str


def _attach(message: EmailMessage, path: Path) -> None:
    """Attach a file, guessing its MIME type from the name."""
    if not path.is_file():
        raise MailError(f"Attachment not found: {path}")
    guessed, _ = mimetypes.guess_type(path.name)
    maintype, _, subtype = (guessed or "application/octet-stream").partition("/")
    message.add_attachment(
        path.read_bytes(),
        maintype=maintype,
        subtype=subtype or "octet-stream",
        filename=path.name,
    )


class Mailer:
    """Sends RFQ emails. One connection per ``send_many`` batch."""

    def __init__(self, config: SMTPConfig, dry_run: bool = False):
        self.config = config
        self.dry_run = dry_run

    def _connect(self) -> smtplib.SMTP:
        context = ssl.create_default_context()
        if self.config.use_ssl:
            server: smtplib.SMTP = smtplib.SMTP_SSL(
                self.config.host, self.config.port, context=context, timeout=30
            )
        else:
            server = smtplib.SMTP(self.config.host, self.config.port, timeout=30)
            server.ehlo()
            if self.config.use_starttls:
                server.starttls(context=context)
                server.ehlo()
        server.login(self.config.username, self.config.password)
        return server

    def build_message(
        self,
        to_email: str,
        to_name: Optional[str],
        subject: str,
        text: str,
        html: Optional[str] = None,
        attachments: Optional[list[str | Path]] = None,
    ) -> EmailMessage:
        message = EmailMessage()
        message["From"] = formataddr((self.config.from_name, self.config.from_email))
        message["To"] = formataddr((to_name or "", to_email))
        message["Subject"] = subject
        message["Date"] = formatdate(localtime=True)
        message["Message-ID"] = make_msgid(domain=self.config.from_email.split("@")[-1])
        if self.config.reply_to:
            message["Reply-To"] = self.config.reply_to
        message.set_content(text)
        if html:
            message.add_alternative(html, subtype="html")
        for attachment in attachments or []:
            _attach(message, Path(attachment))
        return message

    def send(self, message: EmailMessage) -> SentMessage:
        """Send a single message, opening and closing its own connection."""
        return self.send_many([message])[0]

    def send_many(self, messages: list[EmailMessage]) -> list[SentMessage]:
        """Send a batch over one connection.

        Raises :class:`MailError` on the first failure; messages already sent
        are reported through the exception's ``sent`` attribute.
        """
        sent: list[SentMessage] = []
        if not messages:
            return sent

        if self.dry_run:
            for message in messages:
                log.info("DRY RUN - not sending to %s: %s", message["To"], message["Subject"])
                sent.append(
                    SentMessage(
                        to=message["To"], subject=message["Subject"], message_id=message["Message-ID"]
                    )
                )
            return sent

        try:
            server = self._connect()
        except (smtplib.SMTPException, OSError, ssl.SSLError) as exc:
            raise MailError(f"SMTP connection to {self.config.host} failed: {exc}") from exc

        try:
            for message in messages:
                try:
                    server.send_message(message)
                except smtplib.SMTPException as exc:
                    error = MailError(f"Failed sending to {message['To']}: {exc}")
                    error.sent = sent  # type: ignore[attr-defined]
                    raise error from exc
                sent.append(
                    SentMessage(
                        to=message["To"],
                        subject=message["Subject"],
                        message_id=message["Message-ID"],
                    )
                )
                log.info("Sent %s to %s", message["Subject"], message["To"])
        finally:
            try:
                server.quit()
            except smtplib.SMTPException:
                server.close()
        return sent
