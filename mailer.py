"""Outgoing email over SMTP, for the trainer chat's send_email tool.

Settings come from the environment (.env), read at send time:
SMTP_HOST, SMTP_PORT (587 = STARTTLS, 465 = SSL), SMTP_USER, SMTP_PASSWORD,
and MAIL_FROM (defaults to SMTP_USER when that is an email address).
On Opalstack: SMTP_HOST=smtp.us.opalstack.com, SMTP_USER is the mailbox
name, and MAIL_FROM must be an address on a domain in the Opalstack dashboard.
"""
import os
import smtplib
import ssl
from email.message import EmailMessage

SMTP_TIMEOUT = 20  # seconds; the chat request waits for the send


class MailError(Exception):
    """Mail isn't set up, or the server refused or couldn't be reached."""


def _settings():
    user = os.environ.get("SMTP_USER", "").strip()
    sender = os.environ.get("MAIL_FROM", "").strip() or (user if "@" in user else "")
    try:
        port = int(os.environ.get("SMTP_PORT") or 587)
    except ValueError:
        port = 587
    return {
        "host": os.environ.get("SMTP_HOST", "").strip(),
        "port": port,
        "user": user,
        "password": os.environ.get("SMTP_PASSWORD", ""),
        "sender": sender,
    }


def is_configured():
    s = _settings()
    return bool(s["host"] and s["sender"])


def send_mail(to, subject, body):
    """Send a plain-text email. Raises MailError on any failure."""
    s = _settings()
    if not (s["host"] and s["sender"]):
        raise MailError("Email isn't set up (SMTP_HOST and MAIL_FROM).")
    msg = EmailMessage()
    msg["From"] = s["sender"]
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(body)
    context = ssl.create_default_context()
    try:
        if s["port"] == 465:
            conn = smtplib.SMTP_SSL(s["host"], s["port"], timeout=SMTP_TIMEOUT, context=context)
        else:
            conn = smtplib.SMTP(s["host"], s["port"], timeout=SMTP_TIMEOUT)
        with conn as smtp:
            if s["port"] != 465:
                smtp.starttls(context=context)
            if s["user"]:
                smtp.login(s["user"], s["password"])
            smtp.send_message(msg)
    except (smtplib.SMTPException, OSError) as e:
        raise MailError(str(e)) from e
