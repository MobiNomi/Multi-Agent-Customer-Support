"""Sending email.

EMAIL_BACKEND picks how:
- console (the default): nothing leaves your computer. Each email is written to the server log and kept in
  the database; in demo mode you can read it, and click its links, at /dev/outbox.
- smtp: through any SMTP server (Gmail with an app password, Brevo, Mailgun, Amazon SES, your host's mail
  server). Set SMTP_HOST, SMTP_PORT, SMTP_USERNAME, SMTP_PASSWORD.
- resend or brevo: through that service's HTTPS API (RESEND_API_KEY or BREVO_API_KEY). Use one of these on
  cloud hosts that block SMTP ports, such as Render's free plan or Railway's Hobby plan.

EMAIL_FROM is the sender for all of them. The text of real emails is never stored, because it contains
one-time links. Check your settings with: python -m scripts.send_test_email you@example.com
"""
import logging
import smtplib
import socket
import ssl
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import formataddr, parseaddr
from typing import List, Optional, Tuple

import httpx

from app.config import get_settings
from app.database.connection import session_scope
from app.database.models import EmailLog, utcnow_naive

logger = logging.getLogger(__name__)
BACKENDS = ("console", "smtp", "resend", "brevo")
RESEND_URL = "https://api.resend.com/emails"
BREVO_URL = "https://api.brevo.com/v3/smtp/email"
TIMEOUT = 15


@dataclass(frozen=True)
class Email:
    to: str
    subject: str
    text: str
    kind: str                          # reset_password, verify_email, invite, test
    business_id: Optional[str] = None
    sender_name: Optional[str] = None  # shown as the From name, e.g. the business's name


class EmailError(Exception):
    """An email provider said no. `message` explains it in plain words."""


def send(email: Email) -> str:
    """Send (or, with the console backend, record) one email. Returns its status: logged, sent or failed.

    Never raises: a failed email is logged and recorded, and the request that caused it still succeeds,
    so nobody learns from an error whether an address has an account.
    """
    settings = get_settings()
    status, error, body = "logged", None, None
    if settings.email_backend in ("smtp", "resend", "brevo"):
        try:
            deliver(email)
            status = "sent"
            logger.info("Email sent to %s: %s", _mask(email.to), email.subject)
        except Exception as exc:
            status, error = "failed", explain(exc)[:500]
            logger.warning("Email to %s (%s) failed: %s", _mask(email.to), email.kind, error)
    else:
        if settings.email_backend != "console":
            logger.warning("EMAIL_BACKEND=%r isn't known; using console", settings.email_backend)
        body = email.text
        logger.info("Email NOT sent (EMAIL_BACKEND=console) to %s: %s. Read it at /dev/outbox.",
                    email.to, email.subject)
    with session_scope() as s:
        s.add(EmailLog(business_id=email.business_id, to_address=email.to, subject=email.subject[:300],
                       kind=email.kind, status=status, error=error, body=body, created_at=utcnow_naive()))
    return status


def deliver(email: Email) -> None:
    """Hand the email to the configured provider. Raises on any failure (see explain())."""
    settings = get_settings()
    backend = settings.email_backend
    if backend == "smtp":
        _send_smtp(email, settings)
    elif backend == "resend":
        _send_resend(email, settings)
    elif backend == "brevo":
        _send_brevo(email, settings)
    else:
        raise EmailError(f"EMAIL_BACKEND is {backend!r}, which doesn't send anything. "
                         "Set it to smtp, resend or brevo.")


def sender(settings, name: Optional[str]) -> Tuple[str, str]:
    """(display name, address) for the From line."""
    display, address = parseaddr(settings.smtp_from)
    return (name or display or "Support"), address


# ---------- providers ----------

def _send_smtp(email: Email, settings) -> None:
    if not settings.smtp_host:
        raise EmailError("SMTP_HOST is not set. For Gmail use smtp.gmail.com.")
    name, address = sender(settings, email.sender_name)
    msg = EmailMessage()
    msg["From"] = formataddr((name, address))
    msg["To"] = email.to
    msg["Subject"] = email.subject
    msg.set_content(email.text)
    context = ssl.create_default_context()
    if settings.smtp_port == 465:          # "SSL/TLS" port: encrypted from the start
        server = smtplib.SMTP_SSL(settings.smtp_host, settings.smtp_port, timeout=TIMEOUT, context=context)
    else:                                  # 587 / 25: plain first, then upgraded with STARTTLS
        server = smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=TIMEOUT)
    with server:
        if settings.smtp_port != 465 and settings.smtp_starttls:
            server.starttls(context=context)
        if settings.smtp_username:
            server.login(settings.smtp_username, settings.smtp_password or "")
        server.send_message(msg)


def _send_resend(email: Email, settings) -> None:
    if not settings.resend_api_key:
        raise EmailError("RESEND_API_KEY is not set.")
    name, address = sender(settings, email.sender_name)
    res = httpx.post(RESEND_URL, timeout=TIMEOUT,
                     headers={"Authorization": f"Bearer {settings.resend_api_key}", "Accept": "application/json"},
                     json={"from": formataddr((name, address)), "to": [email.to], "subject": email.subject,
                           "text": email.text})
    if res.status_code >= 300:
        raise EmailError(f"Resend answered {res.status_code}: {_api_message(res)}")


def _send_brevo(email: Email, settings) -> None:
    if not settings.brevo_api_key:
        raise EmailError("BREVO_API_KEY is not set.")
    name, address = sender(settings, email.sender_name)
    res = httpx.post(BREVO_URL, timeout=TIMEOUT,
                     headers={"api-key": settings.brevo_api_key, "Accept": "application/json"},
                     json={"sender": {"name": name, "email": address}, "to": [{"email": email.to}],
                           "subject": email.subject, "textContent": email.text})
    if res.status_code >= 300:
        raise EmailError(f"Brevo answered {res.status_code}: {_api_message(res)}")


def _api_message(res: httpx.Response) -> str:
    try:
        data = res.json()
        return str(data.get("message") or data.get("error") or data)[:300]
    except ValueError:
        return res.text[:300] or "no details"


# ---------- explaining failures ----------

def explain(exc: BaseException) -> str:
    """A failure in plain words, with what to do about it."""
    settings = get_settings()
    text = str(exc)
    low = text.lower()
    if isinstance(exc, smtplib.SMTPAuthenticationError):
        hint = ("Gmail needs an App Password (turn on 2-Step Verification, then create one at "
                "myaccount.google.com/apppasswords); your normal password won't work."
                if "gmail" in (settings.smtp_host or "") else "Check SMTP_USERNAME and SMTP_PASSWORD.")
        return f"The mail server refused the username or password ({exc.smtp_code}). {hint}"
    if isinstance(exc, smtplib.SMTPSenderRefused):
        return (f"The mail server won't send from {settings.smtp_from!r}. Set EMAIL_FROM to an address you're "
                "allowed to send from (for Gmail: your own Gmail address).")
    if isinstance(exc, smtplib.SMTPRecipientsRefused):
        return "The mail server refused the recipient address. Check that it's typed correctly."
    if isinstance(exc, (socket.timeout, TimeoutError, httpx.TimeoutException)) or "timed out" in low:
        return (f"Timed out connecting to the mail service ({text}). Cloud hosts often block SMTP ports "
                "(Render's free plan, Railway's Hobby plan): use EMAIL_BACKEND=resend or brevo, which send over "
                "HTTPS. On your own computer, check your internet connection or firewall.")
    if isinstance(exc, (ConnectionError, OSError, httpx.ConnectError)) and not isinstance(exc, EmailError):
        return (f"Couldn't connect to the mail service ({text}). Check SMTP_HOST and SMTP_PORT (587 or 465). "
                "If this runs on a cloud host, its SMTP ports may be blocked: use EMAIL_BACKEND=resend or brevo.")
    if isinstance(exc, EmailError):
        if " 401" in text or "unauthorized" in low or "key not found" in low:
            return f"{text}. The API key is wrong, deleted or doesn't allow sending: create a new one."
        if "only send testing emails to your own email" in low:
            return (f"{text}. Resend's test sender (onboarding@resend.dev) only delivers to your own Resend "
                    "account email. Verify your domain at resend.com/domains and use an address on it as EMAIL_FROM.")
        if "domain is not verified" in low or "not verified" in low or "sender" in low and "valid" in low:
            return (f"{text}. Verify the sender: add your domain (or, on Brevo, your sender address) in the "
                    "provider's dashboard and use an address on it as EMAIL_FROM.")
        return text
    return f"{type(exc).__name__}: {text}"


def check() -> Tuple[bool, str]:
    """Whether email is set up to really send, without sending anything (for check_connections)."""
    settings = get_settings()
    backend = settings.email_backend
    if backend == "console":
        return False, "not sending: EMAIL_BACKEND=console keeps emails at /dev/outbox"
    if backend == "smtp":
        if not settings.smtp_host:
            return False, "EMAIL_BACKEND=smtp but SMTP_HOST is not set"
        try:
            context = ssl.create_default_context()
            if settings.smtp_port == 465:
                server = smtplib.SMTP_SSL(settings.smtp_host, settings.smtp_port, timeout=TIMEOUT, context=context)
            else:
                server = smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=TIMEOUT)
            with server:
                if settings.smtp_port != 465 and settings.smtp_starttls:
                    server.starttls(context=context)
                if settings.smtp_username:
                    server.login(settings.smtp_username, settings.smtp_password or "")
        except Exception as exc:
            return False, explain(exc)
        return True, f"smtp {settings.smtp_host}:{settings.smtp_port}, signed in, from {settings.smtp_from}"
    if backend in ("resend", "brevo"):
        key = settings.resend_api_key if backend == "resend" else settings.brevo_api_key
        if not key:
            return False, f"EMAIL_BACKEND={backend} but {backend.upper()}_API_KEY is not set"
        return True, (f"{backend} API key set, from {settings.smtp_from}. Send a real one with "
                      "python -m scripts.send_test_email you@example.com")
    return False, f"EMAIL_BACKEND={backend!r} isn't known (use console, smtp, resend or brevo)"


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
