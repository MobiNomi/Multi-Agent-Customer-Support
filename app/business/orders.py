"""Orders as customers and the assistant see them.

Order numbers
    A shop's order number is what the customer sees on their receipt: "#1001" in Shopify, "12345" in
    WooCommerce, "ORD-2001" in the demo. It is stored cleaned up ("1001": no spaces, no leading #, capital
    letters) and is unique within the business, never across businesses: two shops can both have order 1001.
    Every lookup from a customer (the assistant's tools, signing in with an order number, cancelling) goes
    through `find_order`, which only ever looks inside one business.

Statuses
    Shops use their own words ("Dispatched", "Out for delivery", "RTO", "Completed"). The assistant shows the
    shop's word, and `stage` says what it means for the rules: only orders that haven't been sent yet (pending
    or processing) can be cancelled in the chat.
"""
import re
from datetime import datetime
from typing import List, Optional

from sqlalchemy import case, func, or_, true

from app.database.connection import session_scope
from app.database.models import STAFF_ROLES, Customer, Order, OrderImport
from app.textnorm import normalize_text

NUMBER_PATTERN = re.compile(r"^[A-Z0-9][A-Z0-9_./-]{0,39}$")
MAX_ORDERS_FOR_ASSISTANT = 20        # newest first; a customer with 300 orders doesn't fill the model's context

STAGES = ("pending", "processing", "shipped", "delivered", "cancelled", "returned", "refunded", "other")
CANCELLABLE = ("pending", "processing")

# First match wins, so "not delivered" is read before "delivered", and "ready to ship" before "ship".
_STAGE_RULES = [
    (r"\bcancel|\bvoid", "cancelled"),
    (r"refund", "refunded"),
    (r"\breturn|\brto\b|\brts\b", "returned"),
    (r"\bundeliver|\bnot delivered|\bfailed deliver|\bdelivery fail|\battempt", "shipped"),
    (r"\bpartial", "shipped"),
    (r"ready (?:to|for) (?:ship|pick|dispatch)|awaiting (?:ship|fulfil|dispatch|courier|pick)|"
     r"not (?:yet )?(?:shipped|dispatched|picked)|\bunshipped|"
     r"to be (?:shipped|dispatched)|\bunfulfil|not fulfil", "processing"),
    (r"out for deliver|\bship|\bdispatch|\btransit|\bfulfil|\bbooked|\bpicked up|\bcourier|\bon the way|^sent\b|"
     r"\barrived|in delivery", "shipped"),
    (r"\bdeliver|\bcomplete", "delivered"),
    (r"\bprocess|\bconfirm|\bpack|\bprepar|in progress|^new\b|\baccepted|\bopen\b", "processing"),
    (r"\bpending|\bawaiting|\bunpaid|\bhold|\bdraft", "pending"),
]
_STAGE_RULES = [(re.compile(p), stage) for p, stage in _STAGE_RULES]


def normalize_number(text) -> str:
    """ " #1001 " -> "1001", "ord-2001" -> "ORD-2001". Excel's 1001.0 -> "1001"."""
    if isinstance(text, float) and text.is_integer():
        text = int(text)
    return re.sub(r"\s+", "", normalize_text(str(text or ""))).lstrip("#").upper()


def valid_number(number: str) -> bool:
    return bool(NUMBER_PATTERN.match(number or ""))


def find_order(session, business_id: str, number: str) -> Optional[Order]:
    """The business's order with this number (as typed by anyone), or None. Never another business's."""
    number = normalize_number(number)
    if not business_id or not valid_number(number):
        return None
    return session.query(Order).filter(Order.business_id == business_id, Order.number == number).first()


def stage(status: Optional[str]) -> str:
    """What a status means: pending, processing, shipped, delivered, cancelled, returned, refunded or other."""
    text = re.sub(r"[_\-]+", " ", (status or "").strip().lower())
    text = re.sub(r"^wc ", "", text)                 # WooCommerce's internal names: wc-processing
    for pattern, name in _STAGE_RULES:
        if pattern.search(text):
            return name
    return "other"


def can_cancel(status: Optional[str]) -> bool:
    return stage(status) in CANCELLABLE


def tidy_words(text, limit: int = 40) -> str:
    """ "out_for_delivery" -> "Out for delivery", "DELIVERED" -> "Delivered"; "RTO" and "TCS" stay."""
    text = re.sub(r"\s+", " ", re.sub(r"[_]+", " ", normalize_text(str(text or "")))).strip()
    text = re.sub(r"^wc-", "", text, flags=re.I)
    if not text:
        return ""
    if text.isupper() and len(text) <= 4:
        return text[:limit]
    if text.islower() or text.isupper():
        text = text[0].upper() + text[1:].lower()
    return text[:limit]


def payment_words(text) -> str:
    """How a payment column reads: "paid" -> "Paid", "COD" / "Cash on Delivery (COD)" -> "Cash on delivery"."""
    words = tidy_words(text, 40)
    low = words.lower()
    if low in ("cod", "c.o.d", "c.o.d.") or "cash on delivery" in low:
        return "Cash on delivery"
    if low.startswith("partially "):
        return "Partly " + low.split(" ", 1)[1]
    return words


# ---------- what the assistant and the customer see ----------

def _day(value) -> Optional[str]:
    return value.strftime("%Y-%m-%d") if value else None


def order_facts(o: Order) -> dict:
    """One order for the assistant's tools and the customer's data download. Empty details are left out."""
    facts = {"order_id": o.number or o.id, "date": _day(o.created_at), "amount": o.amount, "status": o.status}
    for key, value in (("items", o.items), ("courier", o.courier), ("tracking_number", o.tracking_number),
                       ("payment", o.payment_status)):
        if value:
            facts[key] = value
    return facts


def newest_first(orders: List[Order]) -> List[Order]:
    def key(o: Order):
        when = o.created_at.replace(tzinfo=None) if o.created_at else datetime.min
        return when, o.number or o.id
    return sorted(orders, key=key, reverse=True)


# ---------- the setup panel's list ----------

def _order_row(o: Order, c: Optional[Customer]) -> dict:
    email = c.email if c is not None and not c.email.endswith(".invalid") else None
    return {"number": o.number or o.id, "customer": c.name if c is not None else None, "email": email,
            "phone": c.phone if c is not None else None, "amount": o.amount, "status": o.status,
            "stage": stage(o.status), "date": _day(o.created_at), "items": o.items, "courier": o.courier,
            "tracking_number": o.tracking_number, "payment": o.payment_status}


def _import_row(i: OrderImport) -> dict:
    return {"id": i.id, "file_name": i.file_name, "created_at": i.created_at.isoformat() + "Z" if i.created_at else None,
            "created_by": i.created_by, "rows": i.rows, "orders_added": i.orders_added,
            "orders_updated": i.orders_updated, "orders_unchanged": i.orders_unchanged,
            "customers_added": i.customers_added, "skipped": i.skipped}


def overview(business_id: str, query: str = "", limit: int = 50) -> dict:
    """Counts, the newest orders (or the ones matching `query`: number, name, email or phone) and recent imports."""
    query = normalize_text(query or "").strip()[:100]
    with session_scope() as s:
        base = s.query(Order).filter(Order.business_id == business_id)
        total = base.count()
        customers = (s.query(func.count(func.distinct(Order.customer_id)))
                     .filter(Order.business_id == business_id).scalar() or 0)
        by_stage = {}
        for status, n in (s.query(Order.status, func.count()).filter(Order.business_id == business_id)
                          .group_by(Order.status)):
            key = stage(status)
            by_stage[key] = by_stage.get(key, 0) + n
        rows = s.query(Order, Customer).outerjoin(Customer, Customer.id == Order.customer_id) \
            .filter(Order.business_id == business_id)
        if query:
            like = f"%{query.lower()}%"
            digits = re.sub(r"\D", "", query)
            conditions = [Order.number == normalize_number(query), func.lower(Order.number).like(like),
                          func.lower(Customer.name).like(like), func.lower(Customer.email).like(like),
                          func.lower(Order.tracking_number).like(like)]
            if len(digits) >= 7:                          # a phone number, however it's written
                conditions.append(Customer.phone.like(f"%{digits[-10:]}%"))
            rows = rows.filter(or_(*conditions), or_(Customer.role.is_(None), Customer.role.notin_(STAFF_ROLES)))
        matched = rows.count() if query else total
        exact = case((Order.number == normalize_number(query), 0), else_=1) if query else case((true(), 1))
        found = rows.order_by(exact, Order.created_at.desc().nulls_last(), Order.number.desc()).limit(limit).all()
        imports = (s.query(OrderImport).filter(OrderImport.business_id == business_id)
                   .order_by(OrderImport.id.desc()).limit(5).all())
        return {"total": total, "customers": customers, "by_stage": by_stage, "query": query, "matched": matched,
                "orders": [_order_row(o, c) for o, c in found], "imports": [_import_row(i) for i in imports]}


def count(business_id: str) -> int:
    with session_scope() as s:
        return s.query(Order).filter(Order.business_id == business_id).count()
