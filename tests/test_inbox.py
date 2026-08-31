"""Parsing supplier replies off the wire."""

from __future__ import annotations

import io
from email.message import EmailMessage

from openpyxl import Workbook

from procurement.inbox import extract_attachment_text, parse_message


def build_raw(
    *,
    subject: str = "Re: RFQ",
    body: str = "plain text body",
    html: str | None = None,
    attachments: list[tuple[str, str, bytes]] | None = None,
    headers: dict[str, str] | None = None,
) -> bytes:
    message = EmailMessage()
    message["From"] = "Dana Sales <Dana@Acme.Example>"
    message["To"] = "buyer@corp.example"
    message["Subject"] = subject
    message["Date"] = "Mon, 02 Mar 2026 11:30:00 +0000"
    message["Message-ID"] = "<reply-1@acme.example>"
    for key, value in (headers or {}).items():
        message[key] = value
    message.set_content(body)
    if html:
        message.add_alternative(html, subtype="html")
    for filename, subtype, data in attachments or []:
        message.add_attachment(
            data, maintype="application", subtype=subtype, filename=filename
        )
    return message.as_bytes()


def test_parses_headers_and_lowercases_the_sender():
    message = parse_message(build_raw(), uid="7")

    assert message.uid == "7"
    assert message.from_email == "dana@acme.example"
    assert message.from_name == "Dana Sales"
    assert message.message_id == "<reply-1@acme.example>"
    assert message.received_at.year == 2026
    assert "plain text body" in message.body


def test_decodes_an_encoded_subject():
    raw = build_raw(subject="=?utf-8?B?UsOpOiBSRlEgcXVvdGU=?=")
    assert parse_message(raw, uid="1").subject == "Ré: RFQ quote"


def test_falls_back_to_html_when_there_is_no_plain_text():
    raw = build_raw(
        body="",
        html="<html><body><p>Cement</p><table><tr><td>200 bag</td>"
        "<td>&amp; $4.50</td></tr></table><script>x</script></body></html>",
    )
    body = parse_message(raw, uid="1").body

    assert "Cement" in body
    assert "200 bag" in body
    assert "& $4.50" in body
    assert "script" not in body


def test_threading_headers_are_captured():
    raw = build_raw(
        headers={"In-Reply-To": "<orig@corp.example>", "References": "<a@x> <orig@corp.example>"}
    )
    message = parse_message(raw, uid="1")

    assert message.in_reply_to == "<orig@corp.example>"
    assert message.references == ["<a@x>", "<orig@corp.example>"]


def test_csv_attachment_text_is_extracted_and_searchable():
    raw = build_raw(
        body="Quote attached",
        attachments=[("quote.csv", "octet-stream", b"item,price\ncement,4.50\n")],
    )
    message = parse_message(raw, uid="1")

    assert len(message.attachments) == 1
    assert "cement,4.50" in message.attachments[0].text
    assert "cement,4.50" in message.searchable_text()


def test_xlsx_attachment_rows_are_extracted():
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Quote"
    sheet.append(["Item", "Qty", "Unit price"])
    sheet.append(["Portland cement", 200, 4.5])
    buffer = io.BytesIO()
    workbook.save(buffer)

    text = extract_attachment_text("quote.xlsx", "application/octet-stream", buffer.getvalue())
    assert "sheet: Quote" in text
    assert "Portland cement" in text and "200" in text


def test_an_unreadable_attachment_is_noted_not_raised():
    text = extract_attachment_text("quote.pdf", "application/pdf", b"not a real pdf")
    assert "could not read attachment" in text


def test_an_unknown_attachment_type_yields_no_text():
    assert extract_attachment_text("logo.png", "image/png", b"\x89PNG") == ""


def test_a_missing_date_header_does_not_crash():
    raw = b"From: a@b.example\r\nSubject: hi\r\n\r\nbody\r\n"
    message = parse_message(raw, uid="1")
    assert message.received_at is not None
    assert message.message_id.startswith("<generated-")
