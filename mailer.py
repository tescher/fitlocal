"""Outgoing email, for the trainer chat's send_email tool.

With no settings, mail goes through the server's own sendmail program when it
has one (Opalstack does, at /usr/local/bin/sendmail), so nothing needs setting
up there. SENDMAIL_PATH picks another program, or "off" turns this off.

To use an SMTP server instead, set in .env (read at send time):
SMTP_HOST, SMTP_PORT (587 = STARTTLS, 465 = SSL), SMTP_USER, SMTP_PASSWORD,
and MAIL_FROM (defaults to SMTP_USER when that is an email address).
MAIL_FROM is optional with sendmail, which then uses the server's default.
"""
import os
import shutil
import smtplib
import ssl
import subprocess
from email.message import EmailMessage

SMTP_TIMEOUT = 20  # seconds; the chat request waits for the send
SENDMAIL_CANDIDATES = ("/usr/local/bin/sendmail", "/usr/sbin/sendmail", "/usr/lib/sendmail")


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


def find_sendmail():
    """The server's sendmail program, or None."""
    configured = os.environ.get("SENDMAIL_PATH", "").strip()
    if configured.lower() == "off":
        return None
    if configured:
        return configured if os.access(configured, os.X_OK) else None
    for path in SENDMAIL_CANDIDATES:
        if os.access(path, os.X_OK):
            return path
    return shutil.which("sendmail")


def _use_smtp(s):
    return bool(s["host"] and s["sender"])


def is_configured():
    return _use_smtp(_settings()) or find_sendmail() is not None


def send_mail(to, subject, body):
    """Send a plain-text email. Raises MailError on any failure."""
    s = _settings()
    msg = EmailMessage()
    if s["sender"]:
        msg["From"] = s["sender"]
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(body)
    if not _use_smtp(s):
        sendmail = find_sendmail()
        if sendmail is None:
            raise MailError("Email isn't set up: no SMTP_HOST/MAIL_FROM and no sendmail program.")
        _send_with_sendmail(sendmail, msg)
        return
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


def _send_with_sendmail(path, msg):
    """Hand the message to the local sendmail; -t reads the recipient from To."""
    try:
        result = subprocess.run([path, "-t", "-oi"], input=msg.as_bytes(),
                                capture_output=True, timeout=SMTP_TIMEOUT)
    except (OSError, subprocess.SubprocessError) as e:
        raise MailError(str(e)) from e
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or b"").decode(errors="replace").strip()[:300]
        raise MailError(f"sendmail exited {result.returncode}: {detail}")
