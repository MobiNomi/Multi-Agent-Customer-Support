"""Looking after accounts by email: forgot password, change password, confirm an owner's email, team invites.

Functions here change the database and return the Email to send; the API sends it in the background after
answering, so a slow mail server never slows the page down, and the answer is the same whether or not an
address has an account.
"""
import logging
from dataclasses import dataclass
from datetime import timedelta
from typing import Optional, Tuple

from app.auth import links
from app.auth.passwords import MIN_PASSWORD_LENGTH, burn_verify_time, hash_password, verify_password
from app.auth.service import (COMMON_PASSWORDS, AccountLocked, AuthUser, _find_by_email, _now, _to_user)
from app.config import get_settings
from app.database.connection import session_scope
from app.database.models import STAFF_ROLES, Business, Customer
from app.email.service import Email, _mask

logger = logging.getLogger(__name__)

RESETS_PER_HOUR = 3            # reset emails per account per hour (more requests are quietly ignored)
VERIFICATIONS_PER_HOUR = 3
ROLE_WORDS = {"owner": "an owner", "staff": "a support agent"}


@dataclass(frozen=True)
class LinkInfo:
    purpose: str
    name: str
    email_hint: str          # f***@example.com: enough to recognise, not enough to harvest
    business_name: str
    role: str


class WrongPassword(Exception):
    pass


def _hint(email: str) -> str:
    name, _, domain = email.partition("@")
    return f"{name[:1]}***@{domain}"


def _business_name(account: Customer) -> str:
    return account.business.name if account.business else "Support"


def validate_new_password(password: str, email: str) -> None:
    if len(password) < MIN_PASSWORD_LENGTH:
        raise ValueError(f"Use a password of at least {MIN_PASSWORD_LENGTH} characters.")
    if len(password) > 256:
        raise ValueError("Use a password of 256 characters or fewer.")
    if password.lower() in COMMON_PASSWORDS or password.lower() == email.split("@")[0].lower():
        raise ValueError("That password is too easy to guess. Choose a less common one.")


def _set_password(account: Customer, password: str) -> int:
    """Store a new password and sign the account out everywhere else. Returns the new token version."""
    account.password_hash = hash_password(password)
    account.token_version = (account.token_version or 0) + 1
    account.failed_logins, account.locked_until = 0, None
    return account.token_version


def where_to_go(user: AuthUser) -> str:
    """The page someone lands on after using a link."""
    if user.is_staff:
        return "/staff"
    return f"/b/{user.business_slug}" if user.business_slug else "/"


# ---------- forgot password ----------

def password_reset_email(email: str, base_url: str, business_id: Optional[str] = None,
                         staff: bool = False) -> Optional[Email]:
    """The reset email to send, or None (no such account, removed, or too many requests this hour).

    Callers must answer the same either way, so nobody can find out which addresses have accounts.
    """
    with session_scope() as s:
        account = _find_by_email(s, email, business_id=business_id, staff=staff)
        if staff:
            who = "team account"
        else:
            asked_at = s.get(Business, business_id) if business_id else None
            who = f"account at {asked_at.name if asked_at else business_id} (asked on its chat page)"
        if account is None or account.disabled_at is not None:
            # Only in the server's log: the person asking gets the same answer either way.
            logger.info("Forgot password: no %s for %s, so no email was sent. "
                        "(Check which accounts use it: python -m scripts.email_status <email>)", who, _mask(email))
            return None
        if links.made_recently(s, account.id, "reset_password", timedelta(hours=1)) >= RESETS_PER_HOUR:
            logger.info("Forgot password: %s already got %d reset emails this hour, so no email was sent.",
                        _mask(email), RESETS_PER_HOUR)
            return None
        secret = links.create(s, account.id, "reset_password")
        business = _business_name(account)
        text = (f"Hi {account.name},\n\n"
                f"Someone asked to reset the password for your {business} account ({account.email}). "
                f"If it was you, choose a new password here. The link works once and expires in 1 hour:\n\n"
                f"{base_url}/account#reset={secret}\n\n"
                f"If it wasn't you, ignore this email. Your password stays the same.\n")
        return Email(to=account.email, subject=f"Reset your {business} password", text=text,
                     kind="reset_password", business_id=account.business_id, sender_name=business)


def link_info(secret: str, purpose: str) -> LinkInfo:
    """Who a link is for, so the page can say "Set a new password for Fatima at Neel Threads". Raises LinkInvalid."""
    with session_scope() as s:
        account = links.peek(s, secret, purpose)
        return LinkInfo(purpose=purpose, name=account.name, email_hint=_hint(account.email),
                        business_name=_business_name(account), role=account.role or "customer")


def reset_password(secret: str, new_password: str) -> Tuple[AuthUser, int]:
    """Use a reset link to set a new password. Raises LinkInvalid or ValueError (weak password).

    Clicking a link we emailed also proves the person owns the address, so it counts as a confirmation.
    """
    with session_scope() as s:
        account = links.peek(s, secret, "reset_password")
        validate_new_password(new_password, account.email)        # check before using the link up
        account = links.use(s, secret, "reset_password")
        version = _set_password(account, new_password)
        account.email_verified_at = account.email_verified_at or _now()
        _open_business_if_owner(s, account)
        account.last_login_at = _now()
        return _to_user(account), version


# ---------- change password (signed in) ----------

def change_password(account_id: str, current: str, new: str) -> Tuple[AuthUser, int]:
    """Signed-in people change their own password. Wrong current passwords count towards the sign-in
    lockout, so this can't be used to guess passwords. Raises WrongPassword, AccountLocked or ValueError."""
    settings = get_settings()
    outcome, retry_after = "wrong", 0
    with session_scope() as s:
        account = s.get(Customer, account_id)
        if account is None or not account.password_hash:
            burn_verify_time(current)
        else:
            now = _now()
            if account.locked_until and account.locked_until > now:
                outcome, retry_after = "locked", int((account.locked_until - now).total_seconds()) + 1
            elif verify_password(current, account.password_hash):
                validate_new_password(new, account.email)
                if verify_password(new, account.password_hash):
                    raise ValueError("The new password is the same as the old one.")
                version = _set_password(account, new)
                return _to_user(account), version
            else:
                account.failed_logins = (account.failed_logins or 0) + 1
                if account.failed_logins >= settings.login_max_attempts:
                    account.failed_logins = 0
                    account.locked_until = now + timedelta(minutes=settings.login_lock_minutes)
                    outcome, retry_after = "locked", settings.login_lock_minutes * 60
    if outcome == "locked":
        raise AccountLocked(retry_after)
    raise WrongPassword()


# ---------- confirming an owner's email ----------

def _open_business_if_owner(s, account: Customer) -> bool:
    if account.role == "owner" and account.business_id:
        b = s.get(Business, account.business_id)
        if b is not None and b.verified_at is None:
            b.verified_at = _now()
            return True
    return False


def verification_email(account_id: str, base_url: str) -> Optional[Email]:
    """The "confirm your email" message for a new owner, or None (already confirmed, or asked too often)."""
    with session_scope() as s:
        account = s.get(Customer, account_id)
        if account is None or account.email_verified_at is not None:
            return None
        if links.made_recently(s, account.id, "verify_email", timedelta(hours=1)) >= VERIFICATIONS_PER_HOUR:
            return None
        secret = links.create(s, account.id, "verify_email")
        business = _business_name(account)
        text = (f"Hi {account.name},\n\n"
                f"Thanks for setting up {business}. Confirm your email address to open your help page to "
                f"customers. The link works for 48 hours:\n\n"
                f"{base_url}/account#verify={secret}\n\n"
                f"If you didn't sign up, ignore this email and nothing will happen.\n")
        return Email(to=account.email, subject=f"Confirm your email to open {business}'s help page", text=text,
                     kind="verify_email", business_id=account.business_id, sender_name=business)


def verify_email(secret: str) -> AuthUser:
    """Use a confirmation link. The owner's business opens to customers. Raises LinkInvalid."""
    with session_scope() as s:
        account = links.use(s, secret, "verify_email")
        account.email_verified_at = account.email_verified_at or _now()
        _open_business_if_owner(s, account)
        return _to_user(account)


# ---------- team invites ----------

def invite_email(owner: AuthUser, member_id: str, base_url: str) -> Tuple[str, Email]:
    """A fresh invite link for a team member who hasn't joined yet, and the email carrying it.
    Returns (link, email); the owner also sees the link, to send it by WhatsApp if they prefer.
    Raises LookupError if the member isn't a pending invite in the owner's business."""
    with session_scope() as s:
        member = s.get(Customer, member_id)
        if (member is None or member.business_id != owner.business_id or member.role not in STAFF_ROLES
                or member.password_hash or member.disabled_at is not None):
            raise LookupError("No pending invite for that person.")
        secret = links.create(s, member.id, "invite")
        business = _business_name(member)
        link = f"{base_url}/account#invite={secret}"
        text = (f"Hi {member.name},\n\n"
                f"{owner.name} invited you to join {business}'s support team as {ROLE_WORDS.get(member.role, 'a team member')}. "
                f"You'll approve refunds and answer customers' tickets.\n\n"
                f"Choose your password here. The link works for 7 days:\n\n{link}\n\n"
                f"After that, sign in at {base_url}/staff with {member.email}.\n")
        return link, Email(to=member.email, subject=f"{owner.name} invited you to {business} support", text=text,
                           kind="invite", business_id=member.business_id, sender_name=business)


def accept_invite(secret: str, password: str) -> Tuple[AuthUser, int]:
    """Join the team: choose a password and get signed in. Raises LinkInvalid or ValueError."""
    with session_scope() as s:
        account = links.peek(s, secret, "invite")
        validate_new_password(password, account.email)
        account = links.use(s, secret, "invite")
        version = _set_password(account, password)
        account.email_verified_at = account.email_verified_at or _now()
        account.last_login_at = _now()
        return _to_user(account), version
