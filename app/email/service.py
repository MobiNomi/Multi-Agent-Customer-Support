"""Sending email.

EMAIL_BACKEND=console (the default): nothing leaves your computer. Each email is written to the server log
and kept in the database, and in demo mode you can read it, and click its links, at /dev/outbox.

EMAIL_BACKEND=smtp: sent through any SMTP server (Gmail with an app password, Brevo, Mailgun, Amazon SES,
your host's mail server). Set SMTP_HOST, SMTP_PORT, SMTP_USERNAME, SMTP_PASSWORD and SMTP_FROM. The text of
real emails is never stored, because it contains one-time links.
"""
import logging
import smtplib
import ssl
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import formataddr, parseaddr
from typing import List, Optional

from app.config import get_settings
from app.database.connection import session_scope
from app.database.models import EmailLog, utcnow_naive

logger = logging.getLogger(__name__)
BACKENDS = ("console", "smtp")


@dataclass(frozen=True)
class Email:
    to: str
    subject: str
    text: str
    kind: str                          # reset_password, verify_email, invite
    business_id: Optional[str] = None
    sender_name: Optional[str] = None  # shown as the From name, e.g. the business's name


def send(email: Email) -> str:
    """Send (or, with the console backend, record) one email. Returns its status: logged, sent or failed.

    Never raises: a failed email is logged and recorded, and the request that caused it still succeeds,
    so nobody learns from an error whether an address has an account.
    """
    settings = get_settings()
    backend = settings.email_backend
    status, error, body = "logged", None, None
    if backend == "smtp":
        try:
            _send_smtp(email, settings)
            status = "sent"
        except Exception as exc:          # network, login, refused recipient...
            status, error = "failed", f"{type(exc).__name__}: {exc}"[:500]
            logger.warning("Email to %s (%s) failed: %s", _mask(email.to), email.kind, error)
    else:
        if backend not in BACKENDS:
            logger.warning("EMAIL_BACKEND=%r isn't known; using console", backend)
        body = email.text
        logger.info("Email (not sent, EMAIL_BACKEND=console) to %s: %s. Read it at /dev/outbox.",
                    email.to, email.subject)
    with session_scope() as s:
        s.add(EmailLog(business_id=email.business_id, to_address=email.to, subject=email.subject[:300],
                       kind=email.kind, status=status, error=error, body=body, created_at=utcnow_naive()))
    return status


def _send_smtp(email: Email, settings) -> None:
    if not settings.smtp_host:
        raise RuntimeError("SMTP_HOST is not set")
    msg = EmailMessage()
    _, from_address = parseaddr(settings.smtp_from)
    msg["From"] = formataddr((email.sender_name, from_address)) if email.sender_name else settings.smtp_from
    msg["To"] = email.to
    msg["Subject"] = email.subject
    msg.set_content(email.text)
    context = ssl.create_default_context()
    if settings.smtp_port == 465:          # "SSL/TLS" port: encrypted from the start
        server = smtplib.SMTP_SSL(settings.smtp_host, settings.smtp_port, timeout=15, context=context)
    else:                                  # 587 / 25: plain first, then upgraded with STARTTLS
        server = smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=15)
    with server:
        if settings.smtp_port != 465 and settings.smtp_starttls:
            server.starttls(context=context)
        if settings.smtp_username:
            server.login(settings.smtp_username, settings.smtp_password or "")
        server.send_message(msg)


def _mask(address: str) -> str:
    name, _, domain = address.partition("@")
    return f"{name[:2]}***@{domain}"


def outbox(limit: int = 30) -> List[dict]:
    """The latest emails recorded by the console backend (for /dev/outbox)."""
    with session_scope() as s:
        rows = s.query(EmailLog).order_by(EmailLog.id.desc()).limit(limit).all()
        return [{"id": r.id, "to": r.to_address, "subject": r.subject, "kind": r.kind, "status": r.status,
                 "error": r.error, "body": r.body, "created_at": r.created_at.isoformat() + "Z" if r.created_at else None}
                for r in rows]
