"""One-time links for email: reset a password, confirm an email address, join a team.

A link carries a long random secret (/account#reset=<secret>). The database keeps only its SHA-256 hash,
so a stolen copy of the database can't be used to take over accounts. A link works once, expires, and is
replaced when a newer one of the same kind is made for the same person.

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


class LinkInvalid(Exception):
    """Unknown, expired, already used, replaced by a newer link, or for a removed account."""

    def __init__(self, message: str = "This link has expired or was already used. Ask for a new one."):
        super().__init__(message)
        self.message = message


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def create(session, customer_id: str, purpose: str) -> str:
    """Make a new link and return its secret. Older unused links of the same kind stop working."""
    if purpose not in LIFETIMES:
        raise ValueError(f"Unknown link purpose {purpose!r}")
    now = utcnow_naive()
    session.execute(update(AccountLink)
                    .where(AccountLink.customer_id == customer_id, AccountLink.purpose == purpose,
                           AccountLink.used_at.is_(None))
                    .values(used_at=now))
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
        raise LinkInvalid()
    return session.get(Customer, link.customer_id)


def _valid(session, secret: Optional[str], purpose: str) -> AccountLink:
    if not secret or len(secret) > 200:
        raise LinkInvalid()
    link = session.query(AccountLink).filter(AccountLink.token_hash == _hash(secret)).first()
    if link is None or link.purpose != purpose or link.used_at is not None or link.expires_at <= utcnow_naive():
        raise LinkInvalid()
    account = session.get(Customer, link.customer_id)
    if account is None or account.disabled_at is not None:
        raise LinkInvalid()
    return link
