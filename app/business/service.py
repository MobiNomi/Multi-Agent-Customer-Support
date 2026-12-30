"""Businesses: who the assistant works for, how it talks, and the owner who sets it up.

Each business has its own customers, staff, orders, documents and chats. A customer finds their
business's chat at /b/<slug>; the plain / page shows the default business.
"""
import os
import re
from dataclasses import asdict, dataclass
from typing import Optional, Tuple

from sqlalchemy import func

from app.database.connection import session_scope
from app.database.models import Business, Customer, utcnow_naive

TONES = {
    "friendly": "Write in a warm, friendly way, in plain everyday words.",
    "formal": "Write politely and formally, as a professional service desk would.",
    "brief": "Keep every reply very short and to the point: two or three sentences when possible.",
}
CURRENCIES = ("USD", "PKR", "EUR", "GBP", "AED", "SAR", "INR")
CURRENCY_SYMBOLS = {"USD": "$", "EUR": "€", "GBP": "£"}
SLUG_PATTERN = re.compile(r"^[a-z0-9](?:[a-z0-9-]{1,38}[a-z0-9])$")
# Words used by the app's own pages and API, so they can't be a business's link.
RESERVED_SLUGS = frozenset("""
api app admin b static staff setup start signup login logout docs redoc openapi health www help support
default demo
""".split())
LIMITS = {"name": 80, "bot_name": 40, "about": 600, "greeting": 300, "support_email": 254}


@dataclass(frozen=True)
class BusinessProfile:
    id: str
    slug: str
    name: str
    bot_name: str
    about: str
    tone: str
    greeting: str
    support_email: Optional[str]
    currency: str
    knowledge_version: int
    verified: bool = True      # the owner confirmed their email, so customers can use the help page
    guest_chat: bool = True    # visitors can ask questions without signing in (documents only)
    code_sign_in: bool = True  # customers can sign in with an order number and a code sent to their email

    @property
    def is_open(self) -> bool:
        from app.config import get_settings
        return self.verified or not get_settings().require_email_verification

    def as_dict(self) -> dict:
        return asdict(self)


class BusinessNotFound(LookupError):
    pass


def _profile(b: Business) -> BusinessProfile:
    return BusinessProfile(id=b.id, slug=b.slug, name=b.name, bot_name=b.bot_name or "Support assistant",
                           about=b.about or "", tone=b.tone if b.tone in TONES else "friendly",
                           greeting=b.greeting or "", support_email=b.support_email,
                           currency=b.currency or "USD", knowledge_version=b.knowledge_version or 0,
                           guest_chat=b.guest_chat is not False, code_sign_in=b.code_sign_in is not False,
                           verified=b.verified_at is not None)


# ---------- reading ----------

def get_profile(business_id: Optional[str]) -> Optional[BusinessProfile]:
    if not business_id:
        return None
    with session_scope() as s:
        b = s.get(Business, business_id)
        return _profile(b) if b else None


def get_by_slug(slug: Optional[str]) -> Optional[BusinessProfile]:
    slug = (slug or "").strip().lower()
    if not slug:
        return None
    with session_scope() as s:
        b = s.query(Business).filter(Business.slug == slug).first()
        return _profile(b) if b else None


def default_business() -> Optional[BusinessProfile]:
    """The business shown at / : DEFAULT_BUSINESS (a slug) if set, otherwise the oldest one."""
    wanted = get_by_slug(os.getenv("DEFAULT_BUSINESS"))
    if wanted:
        return wanted
    with session_scope() as s:
        b = s.query(Business).order_by(Business.created_at, Business.id).first()
        return _profile(b) if b else None


def resolve(slug: Optional[str]) -> BusinessProfile:
    """The business for a request: the one named by `slug`, or the default. Raises BusinessNotFound."""
    profile = get_by_slug(slug) if slug else default_business()
    if profile is None:
        raise BusinessNotFound("No business with that link." if slug else "No business has been set up yet.")
    return profile


def profile_or_default(business_id: Optional[str]) -> BusinessProfile:
    """For the assistant: the customer's business, or the default for chats from before businesses existed."""
    profile = get_profile(business_id) or default_business()
    if profile is None:   # an empty database; only happens in odd test setups
        return BusinessProfile(id="", slug="", name="our company", bot_name="Support assistant", about="",
                               tone="friendly", greeting="", support_email=None, currency="USD",
                               knowledge_version=0)
    return profile


def business_id_of_customer(customer_id: Optional[str]) -> Optional[str]:
    if not customer_id:
        return None
    with session_scope() as s:
        c = s.get(Customer, customer_id)
        return c.business_id if c else None


def profile_for_state(state: dict) -> BusinessProfile:
    """The business a conversation belongs to: from the graph state, else from the customer (conversations
    saved before businesses existed), else the default business."""
    return profile_or_default(state.get("business_id") or business_id_of_customer(state.get("customer_id")))


# ---------- money ----------

def format_money(amount: Optional[float], currency: str = "USD") -> str:
    """$149.00, Rs 4,500, €20.00, AED 99.00."""
    if amount is None:
        return ""
    if currency == "PKR":
        return f"Rs {amount:,.0f}" if float(amount).is_integer() else f"Rs {amount:,.2f}"
    symbol = CURRENCY_SYMBOLS.get(currency)
    return f"{symbol}{amount:,.2f}" if symbol else f"{currency} {amount:,.2f}"


def currency_of_customer(session, customer_id: str) -> str:
    c = session.get(Customer, customer_id)
    b = c.business if c is not None else None
    return (b.currency if b is not None else None) or "USD"


# ---------- changing ----------

def clean_profile_fields(fields: dict) -> dict:
    """Validate the editable fields. Raises ValueError with a message for the owner."""
    out = {}
    for key in ("name", "bot_name", "about", "greeting", "support_email"):
        if key in fields and fields[key] is not None:
            value = " ".join(str(fields[key]).split()) if key != "about" else str(fields[key]).strip()
            if len(value) > LIMITS[key]:
                raise ValueError(f"Keep the {key.replace('_', ' ')} under {LIMITS[key]} characters.")
            out[key] = value
    if "name" in out and not out["name"]:
        raise ValueError("Enter the business name.")
    if "bot_name" in out and not out["bot_name"]:
        raise ValueError("Give the assistant a name.")
    if out.get("support_email"):
        from app.auth.service import EMAIL_PATTERN
        out["support_email"] = out["support_email"].lower()
        if not EMAIL_PATTERN.match(out["support_email"]):
            raise ValueError("Enter a support email like help@yourshop.com, or leave it empty.")
    elif "support_email" in out:
        out["support_email"] = None
    if fields.get("tone") is not None:
        if fields["tone"] not in TONES:
            raise ValueError(f"Tone must be one of: {', '.join(TONES)}.")
        out["tone"] = fields["tone"]
    for key in ("guest_chat", "code_sign_in"):
        if fields.get(key) is not None:
            out[key] = bool(fields[key])
    if fields.get("currency") is not None:
        currency = str(fields["currency"]).upper()
        if currency not in CURRENCIES:
            raise ValueError(f"Currency must be one of: {', '.join(CURRENCIES)}.")
        out["currency"] = currency
    return out


def update_profile(business_id: str, **fields) -> BusinessProfile:
    changes = clean_profile_fields(fields)
    with session_scope() as s:
        b = s.get(Business, business_id)
        if b is None:
            raise BusinessNotFound("Business not found.")
        for key, value in changes.items():
            setattr(b, key, value)
        b.updated_at = utcnow_naive()
        s.flush()
        return _profile(b)


def validate_slug(slug: str) -> str:
    slug = (slug or "").strip().lower()
    if not SLUG_PATTERN.match(slug):
        raise ValueError("The link name must be 3 to 40 characters: lowercase letters, numbers and dashes, "
                         "not starting or ending with a dash.")
    if slug in RESERVED_SLUGS:
        raise ValueError("That link name is reserved. Choose another.")
    return slug


def slug_from_name(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")[:40].strip("-")
    return slug if len(slug) >= 3 else (slug + "-shop").strip("-")


def _unique_slug(session, base: str) -> str:
    base = base if base not in RESERVED_SLUGS else f"{base}-shop"
    slug, n = base, 2
    while session.query(Business.id).filter(Business.slug == slug).first() is not None:
        suffix = f"-{n}"
        slug, n = base[:40 - len(suffix)] + suffix, n + 1
    return slug


def _next_business_id(session) -> str:
    numbers = [int(bid[4:]) for (bid,) in session.query(Business.id).filter(Business.id.like("BIZ-%"))
               if bid[4:].isdigit()]
    return f"BIZ-{max(numbers, default=1000) + 1}"


class SlugTaken(ValueError):
    pass


def create_business(name: str, owner_name: str, owner_email: str, owner_password: str, slug: Optional[str] = None,
                    about: str = "", currency: str = "USD", bot_name: str = "",
                    verified: bool = False) -> Tuple[BusinessProfile, str]:
    """Create a business and its owner account in one go. Returns (business, owner ID).

    verified=False (sign-up on the web): the help page opens once the owner confirms their email.
    verified=True (an administrator running scripts/create_business.py): open straight away.
    Raises ValueError (bad input), SlugTaken, or app.auth.service.EmailTaken.
    """
    from app.auth.passwords import hash_password
    from app.auth.service import EmailTaken, staff_email_in_use, validate_registration

    fields = clean_profile_fields({"name": name, "about": about, "currency": currency,
                                   "bot_name": bot_name or "Support assistant"})
    owner_name, owner_email = validate_registration(owner_name, owner_email, owner_password)
    wanted = validate_slug(slug) if slug else None
    password_hash = hash_password(owner_password)
    with session_scope() as s:
        if staff_email_in_use(s, owner_email):
            raise EmailTaken()
        if wanted and s.query(Business.id).filter(Business.slug == wanted).first() is not None:
            raise SlugTaken("That link name is already taken. Choose another.")
        now = utcnow_naive()
        b = Business(id=_next_business_id(s), slug=wanted or _unique_slug(s, slug_from_name(fields["name"])),
                     name=fields["name"], bot_name=fields["bot_name"], about=fields.get("about", ""),
                     tone="friendly", greeting="", currency=fields.get("currency", "USD"), knowledge_version=0,
                     verified_at=now if verified else None, created_at=now, updated_at=now)
        s.add(b)
        s.flush()
        from app.auth.service import next_staff_id
        owner = Customer(id=next_staff_id(s), business_id=b.id, name=owner_name, email=owner_email,
                         plan="Staff", role="owner", password_hash=password_hash, last_login_at=now,
                         email_verified_at=now if verified else None)
        s.add(owner)
        s.flush()
        return _profile(b), owner.id


def business_count() -> int:
    with session_scope() as s:
        return s.query(func.count(Business.id)).scalar() or 0
