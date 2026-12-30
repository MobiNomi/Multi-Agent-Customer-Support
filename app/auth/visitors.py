"""Visitors who don't sign in with a password: guests, and sign-in with an order number and an emailed code.

Guests
    Anyone on a business's help page can press "Ask a question" and chat without an account. A guest is a
    customer row with role "guest": no password, no real email (a made-up `...@guest.invalid` address that
    can never receive mail), name "Guest". The assistant answers guests from the documents only: every tool
    that reads or changes an account (orders, payments, refunds, requests, email, tickets) is refused in
    code, whatever the model asks (app/graph/workflow.py). Guest chats count against limits per network
    address and per business per day, and guests with no chat left are deleted by the daily clean-up.

Order number + code
    A customer types an order number and their email. If the order belongs to a customer of this business
    with that email, a 6-digit code is emailed to that address; typing it signs them in as that customer.
    - Nothing tells the visitor whether the order and email matched: a mismatch gets a "decoy" challenge
      with no code, which fails exactly like a wrong code. The email goes out in the background, so the
      answer takes the same time either way.
    - A code works for 10 minutes and allows 5 tries. At most 3 codes per customer per hour (more requests
      quietly get decoys), and per network address limits apply on top.
    - The code is stored only as a keyed hash (HMAC with AUTH_SECRET) bound to its challenge ID.
    - Using a code cancels the customer's other unused codes, confirms their email address, and starts a
      session of at most 24 hours.
"""
import hashlib
import hmac
import logging
import re
import secrets
from dataclasses import dataclass
from datetime import timedelta
from typing import Optional, Tuple

from app.auth.service import EMAIL_PATTERN, AuthUser, _now, _to_user
from app.auth.tokens import _secret
from app.database.connection import session_scope
from app.database.models import Customer, Order, SignInCode
from app.email.service import Email

logger = logging.getLogger(__name__)

GUEST_MINUTES = 7 * 24 * 60          # a guest pass lasts a week
CODE_SESSION_MINUTES = 24 * 60       # signing in with a code lasts a day at most
CODE_MINUTES = 10
MAX_TRIES = 5
CODES_PER_CUSTOMER_PER_HOUR = 3
ORDER_PATTERN = re.compile(r"^[A-Z0-9][A-Z0-9-]{1,39}$")


class CodeProblem(Exception):
    """A code that can't be used: `reason` is expired, used, tries or wrong; `message` says what to do."""

    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason, self.message = reason, message


# ---------- guests ----------

def start_guest(business_id: str) -> AuthUser:
    """A new guest of the business, ready for a session."""
    with session_scope() as s:
        guest_id = f"GST-{secrets.token_hex(6).upper()}"
        guest = Customer(id=guest_id, business_id=business_id, name="Guest", email=f"{guest_id.lower()}@guest.invalid",
                         plan="Guest", role="guest", password_hash=None, created_at=_now(), last_login_at=_now())
        s.add(guest)
        s.flush()
        return _to_user(guest)


# ---------- order number + code ----------

def normalize_order(order_id: str) -> str:
    """ "  ord-2001 " -> "ORD-2001"; spaces and a leading # are dropped."""
    return re.sub(r"\s+", "", (order_id or "")).lstrip("#").upper()


def _hash(challenge: str, code: str) -> str:
    return hmac.new(_secret().encode(), f"{challenge}:{code}".encode(), hashlib.sha256).hexdigest()


@dataclass(frozen=True)
class CodeStart:
    challenge: str
    email: Optional[Email]       # None: no match (or too many codes): nothing to send


def check_code_request(order_id: str, email: str) -> Tuple[str, str]:
    """Normalized (order_id, email), or ValueError for malformed input (which says nothing about any account)."""
    order_id, email = normalize_order(order_id), (email or "").strip().lower()
    if not ORDER_PATTERN.match(order_id):
        raise ValueError("Enter the order number from your order confirmation, like ORD-2001.")
    if not EMAIL_PATTERN.match(email) or len(email) > 254:
        raise ValueError("Enter the email address you used for the order.")
    return order_id, email


def start_code(business_id: str, business_name: str, order_id: str, email: str) -> CodeStart:
    """Create a challenge for "order X, email Y". Raises ValueError only for malformed input."""
    order_id, email = check_code_request(order_id, email)
    now = _now()
    challenge = secrets.token_urlsafe(24)
    with session_scope() as s:
        order = s.get(Order, order_id)
        customer = order.customer if order is not None and order.business_id == business_id else None
        match = (customer is not None and (customer.role or "customer") == "customer" and customer.disabled_at is None
                 and (customer.email or "").strip().lower() == email)
        if match:
            recent = (s.query(SignInCode).filter(SignInCode.customer_id == customer.id,
                                                 SignInCode.created_at >= now - timedelta(hours=1)).count())
            if recent >= CODES_PER_CUSTOMER_PER_HOUR:
                logger.info("Sign-in code not sent for %s: %d codes in the last hour", customer.id, recent)
                match = False
        code = f"{secrets.randbelow(10 ** 6):06d}" if match else None
        s.add(SignInCode(id=challenge, business_id=business_id, customer_id=customer.id if match else None,
                         code_hash=_hash(challenge, code) if match else None, created_at=now,
                         expires_at=now + timedelta(minutes=CODE_MINUTES), attempts=0))
        if not match:
            return CodeStart(challenge, None)
        to, name = customer.email, customer.name
    first = (name or "").split(" ")[0] or "there"
    text = (f"Hi {first},\n\n"
            f"Your code to sign in to {business_name} support is:\n\n"
            f"{code}\n\n"
            f"It works for {CODE_MINUTES} minutes. Type it on the help page where you asked for it.\n\n"
            "Didn't ask for this? Ignore this email. Nobody can sign in without the code.\n")
    return CodeStart(challenge, Email(to=to, subject=f"Your {business_name} sign-in code", text=text,
                                      kind="sign_in_code", business_id=business_id, sender_name=business_name))


def verify_code(business_id: str, challenge: str, code: str) -> Tuple[AuthUser, int]:
    """Sign in with a code. Returns (customer, token_version) or raises CodeProblem."""
    code = re.sub(r"\D", "", code or "")
    now = _now()
    outcome, result = None, None
    with session_scope() as s:
        row = s.get(SignInCode, challenge or "")
        if row is None or row.business_id != business_id or row.expires_at <= now:
            outcome = ("expired", "This code has expired. Ask for a new one.")
        elif row.used_at is not None:
            outcome = ("used", "This code has already been used. Ask for a new one.")
        elif row.attempts >= MAX_TRIES:
            outcome = ("tries", "Too many wrong tries. Ask for a new code.")
        else:
            row.attempts += 1
            good = (row.customer_id is not None and len(code) == 6
                    and hmac.compare_digest(row.code_hash or "", _hash(challenge, code)))
            customer = s.get(Customer, row.customer_id) if good else None
            if customer is None or customer.disabled_at is not None:
                left = MAX_TRIES - row.attempts
                outcome = (("tries", "Too many wrong tries. Ask for a new code.") if left <= 0 else
                           ("wrong", f"That code isn't right. Check the email and try again ({left} "
                                     f"{'try' if left == 1 else 'tries'} left)."))
            else:
                row.used_at = now
                (s.query(SignInCode).filter(SignInCode.customer_id == customer.id, SignInCode.used_at.is_(None))
                 .update({SignInCode.used_at: now}, synchronize_session=False))
                customer.last_login_at = now
                customer.email_verified_at = customer.email_verified_at or now   # the code proves the address
                result = (_to_user(customer), customer.token_version or 0)
    if result is not None:       # raise only after the session committed the try count
        return result
    raise CodeProblem(*outcome)


def delete_old(s) -> Tuple[int, int]:
    """Daily clean-up (inside the caller's session): codes older than a day, and guests with no chat left
    who arrived more than a day ago. Returns (codes, guests) deleted."""
    from app.database.models import Conversation
    cutoff = _now() - timedelta(days=1)
    codes = s.query(SignInCode).filter(SignInCode.created_at < cutoff).delete(synchronize_session=False)
    with_chats = s.query(Conversation.customer_id).filter(Conversation.customer_id.like("GST-%"))
    guests = (s.query(Customer).filter(Customer.role == "guest", Customer.created_at < cutoff,
                                       Customer.id.notin_(with_chats))
              .delete(synchronize_session=False))
    return codes, guests
