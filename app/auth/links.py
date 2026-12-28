"""One-time links for email: reset a password, confirm an email address, join a team.

A link carries a long random secret (/account#reset=<secret>). The database keeps only its SHA-256 hash,
so a stolen copy of the database can't be used to take over accounts. A link works once and expires.
Asking twice doesn't break the first email: every unexpired link works until one of them is used, and then
the others stop working.

The secret sits after the # in the address, so browsers never send it to the server or to other sites:
it can't end up in access logs or in Referer headers.
"""
import hashlib
import secrets
from datetime import timedelta
from typing import Optional

from sqlalchemy import update

from app.database.models import AccountLink, Customer, utcnow_naive

LIFETIMES = {
    "reset_password": timedelta(hours=1),
    "verify_email": timedelta(hours=48),
    "invite": timedelta(days=7),
}


LIFETIME_WORDS = {"reset_password": "1 hour", "verify_email": "48 hours", "invite": "7 days"}

REASONS = {
    "unknown": "This link isn't complete. Some mail apps cut long links in half: open it with the button in the "
               "email, or copy the whole address. You can also ask for a new link.",
    "expired": "This link has expired.",
    "used": "This link has already been used.",
    "removed": "This account has been removed, so its links no longer work.",
}


class LinkInvalid(Exception):
    """A link that doesn't work. `reason`: unknown (wrong or cut off), expired, used, or removed (account gone)."""

    def __init__(self, reason: str = "unknown", purpose: Optional[str] = None):
        message = REASONS.get(reason, REASONS["unknown"])
        if reason == "expired" and purpose in LIFETIME_WORDS:
            message += f" These links work for {LIFETIME_WORDS[purpose]}."
        super().__init__(message)
        self.reason = reason
        self.message = message


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def create(session, customer_id: str, purpose: str) -> str:
    """Make a new link and return its secret. Earlier links of the same kind keep working until one is used."""
    if purpose not in LIFETIMES:
        raise ValueError(f"Unknown link purpose {purpose!r}")
    now = utcnow_naive()
    secret = secrets.token_urlsafe(32)
    session.add(AccountLink(customer_id=customer_id, purpose=purpose, token_hash=_hash(secret), created_at=now,
                            expires_at=now + LIFETIMES[purpose]))
    session.flush()
    return secret


def made_recently(session, customer_id: str, purpose: str, within: timedelta) -> int:
    """How many links of this kind were made for the person in the last `within` (for rate limits)."""
    since = utcnow_naive() - within
    return (session.query(AccountLink)
            .filter(AccountLink.customer_id == customer_id, AccountLink.purpose == purpose,
                    AccountLink.created_at >= since).count())


def peek(session, secret: str, purpose: str) -> Customer:
    """The account a valid link belongs to, without using the link. Raises LinkInvalid."""
    link = _valid(session, secret, purpose)
    return session.get(Customer, link.customer_id)


def use(session, secret: str, purpose: str) -> Customer:
    """Use the link up and return its account. Raises LinkInvalid.

    The link is marked used with a conditional UPDATE, so two clicks at the same moment can't both succeed.
    """
    link = _valid(session, secret, purpose)
    now = utcnow_naive()
    claimed = session.execute(update(AccountLink)
                              .where(AccountLink.id == link.id, AccountLink.used_at.is_(None))
                              .values(used_at=now)).rowcount
    if claimed != 1:
        raise LinkInvalid("used", purpose)
    # The person may have asked twice: the other links in their inbox stop working now.
    session.execute(update(AccountLink)
                    .where(AccountLink.customer_id == link.customer_id, AccountLink.purpose == purpose,
                           AccountLink.used_at.is_(None))
                    .values(used_at=now))
    return session.get(Customer, link.customer_id)


def find(session, secret: Optional[str], purpose: str) -> Optional[AccountLink]:
    """The link a secret belongs to, whatever its state (for "email me a new link"), or None."""
    if not secret or len(secret) > 200:
        return None
    link = session.query(AccountLink).filter(AccountLink.token_hash == _hash(secret)).first()
    return link if link is not None and link.purpose == purpose else None


def _valid(session, secret: Optional[str], purpose: str) -> AccountLink:
    link = find(session, secret, purpose)
    if link is None:
        raise LinkInvalid("unknown", purpose)
    account = session.get(Customer, link.customer_id)
    if account is None or account.disabled_at is not None:
        raise LinkInvalid("removed", purpose)
    if link.used_at is not None:
        raise LinkInvalid("used", purpose)
    if link.expires_at <= utcnow_naive():
        raise LinkInvalid("expired", purpose)
    return link
