"""Demo data. Run `python -m app.database.seed` to wipe and reseed the database.

Two demo businesses, so you can see that each one only ever sees its own data:
- AcmeCloud (USD), a cloud software company: customers Ali and Sara, owner Hina. Chat at / or /b/acmecloud.
- Neel Threads (PKR), an online clothing store: customer Fatima, owner Usman. Chat at /b/neel-threads.
"""
import logging
from datetime import timedelta
from functools import lru_cache

from sqlalchemy import func

from app.auth.passwords import hash_password
from app.config import PROJECT_ROOT, get_settings
from app.database import connection
from app.database.connection import get_engine, init_db, session_scope
from app.database.models import (Base, Business, Customer, Order, Payment, SearchWord, SupportTicket, utcnow,
                                 utcnow_naive)

logger = logging.getLogger(__name__)

# Demo sign-ins. Shown on the sign-in pages only when DEMO_MODE=true.
DEMO_PASSWORD = "demo1234"
ACME_ID, STORE_ID = "BIZ-1001", "BIZ-1002"
DEMO_ACCOUNTS = ("CUS-1001", "CUS-1002", "CUS-2001")
DEMO_STAFF = {"id": "STF-1001", "name": "Hina Raza", "email": "staff@acmecloud.example"}            # AcmeCloud owner
DEMO_STORE_OWNER = {"id": "STF-1002", "name": "Usman Tariq", "email": "owner@neelthreads.example"}  # Neel Threads owner
DEMO_TEAM = (DEMO_STAFF["id"], DEMO_STORE_OWNER["id"])
STORE_KNOWLEDGE_DIR = PROJECT_ROOT / "demo_data" / "neel-threads"

DEMO_BUSINESSES = {
    ACME_ID: dict(id=ACME_ID, slug="acmecloud", name="AcmeCloud", bot_name="Acme Assistant", currency="USD",
                  about="AcmeCloud sells cloud software plans (Free, Pro, Enterprise) with an API for developers.",
                  greeting="Hi, I'm Acme Assistant. Ask me about your plan, a charge, an order or the API.",
                  support_email="support@acmecloud.example", tone="friendly"),
    STORE_ID: dict(id=STORE_ID, slug="neel-threads", name="Neel Threads", bot_name="Neel", currency="PKR",
                   about=("Neel Threads is an online clothing store in Pakistan selling women's lawn suits, kurtas "
                          "and dupattas, with cash on delivery across the country."),
                   greeting="Assalam o alaikum! I'm Neel. Ask me about your order, delivery, returns or sizes.",
                   support_email="help@neelthreads.example", tone="friendly"),
}


@lru_cache(maxsize=1)
def _demo_password_hash() -> str:
    # Hashing is deliberately slow; hash once per process and reuse it for the demo accounts.
    return hash_password(DEMO_PASSWORD)


def _business(key: str) -> Business:
    now = utcnow_naive()
    return Business(**DEMO_BUSINESSES[key], knowledge_version=0, verified_at=now,
                    created_at=now - timedelta(seconds=10 if key == ACME_ID else 0), updated_at=now)


def _acme_rows():
    pw = _demo_password_hash()
    b = ACME_ID
    return [
        Customer(id="CUS-1001", business_id=b, name="Ali Khan", email="ali@example.com", plan="Pro", password_hash=pw),
        Customer(id="CUS-1002", business_id=b, name="Sara Ahmed", email="sara@example.com", plan="Enterprise",
                 password_hash=pw),
        # The owner. Team members use the console at /staff (and owners the setup panel at /setup).
        Customer(id=DEMO_STAFF["id"], business_id=b, name=DEMO_STAFF["name"], email=DEMO_STAFF["email"],
                 plan="Staff", role="owner", password_hash=pw),
        Order(id="ORD-1034", business_id=b, customer_id="CUS-1001", amount=149.00, status="Delivered"),
        Order(id="ORD-1035", business_id=b, customer_id="CUS-1002", amount=2500.00, status="Processing"),
        # Duplicate payment on ORD-1034 is intentional: it drives the billing demo.
        Payment(id="PAY-5001", business_id=b, customer_id="CUS-1001", order_id="ORD-1034", amount=149.00,
                status="Successful", transaction_id="TXN-8921"),
        Payment(id="PAY-5002", business_id=b, customer_id="CUS-1001", order_id="ORD-1034", amount=149.00,
                status="Duplicate", transaction_id="TXN-8922"),
        Payment(id="PAY-5003", business_id=b, customer_id="CUS-1002", order_id="ORD-1035", amount=2500.00,
                status="Successful", transaction_id="TXN-9001"),
        # Sara was charged twice too, so the refund demo works on the Enterprise account as well.
        Payment(id="PAY-5004", business_id=b, customer_id="CUS-1002", order_id="ORD-1035", amount=2500.00,
                status="Duplicate", transaction_id="TXN-9002"),
        SupportTicket(id="TCK-9001", business_id=b, customer_id="CUS-1001", category="Billing", priority="High",
                      status="Open", description="Duplicate charge on ORD-1034",
                      created_at=utcnow() - timedelta(days=3)),   # older than the ticket guard's 1-hour window
    ]


def _store_rows():
    pw = _demo_password_hash()
    b = STORE_ID
    return [
        Customer(id="CUS-2001", business_id=b, name="Fatima Noor", email="fatima@example.com", plan="Customer",
                 phone="+923001234567", password_hash=pw),
        Customer(id=DEMO_STORE_OWNER["id"], business_id=b, name=DEMO_STORE_OWNER["name"],
                 email=DEMO_STORE_OWNER["email"], plan="Staff", role="owner", password_hash=pw),
        # A cash-on-delivery order still being packed (nothing paid yet), and a delivered card order.
        Order(id="ORD-2001", business_id=b, customer_id="CUS-2001", amount=4500.00, status="Processing",
              created_at=utcnow() - timedelta(days=2), items="2 x Embroidered kurta (maroon)",
              payment_status="Cash on delivery"),
        Order(id="ORD-2002", business_id=b, customer_id="CUS-2001", amount=3200.00, status="Delivered",
              created_at=utcnow() - timedelta(days=12), items="Lawn suit (3-piece), Chiffon dupatta",
              courier="TCS", tracking_number="770123456789", payment_status="Paid"),
        Payment(id="PAY-7001", business_id=b, customer_id="CUS-2001", order_id="ORD-2002", amount=3200.00,
                status="Successful", transaction_id="TXN-7001"),
    ]


def _import_starter_documents() -> None:
    from app.business.knowledge import import_folder
    for business_id, folder in ((ACME_ID, get_settings().knowledge_dir), (STORE_ID, STORE_KNOWLEDGE_DIR)):
        try:
            import_folder(business_id, folder)
        except FileNotFoundError:
            logger.warning("No starter documents for %s: %s is missing", business_id, folder)


# Words the clothing store's customers use (often Roman Urdu) -> the words its documents use.
DEMO_STORE_WORDS = (
    (("cod",), "cash on delivery"),
    (("kab milega", "kab aayega", "kab ayega", "kab tak"), "delivery times"),
    (("wapas", "wapsi", "wapis"), "return"),
    (("paise wapas", "paisay wapas"), "refund"),
    (("naap",), "size chart"),
)


def _add_demo_words() -> None:
    now = utcnow_naive()
    with session_scope() as session:
        for customer, document in DEMO_STORE_WORDS:
            session.add(SearchWord(business_id=STORE_ID, customer_words="\n".join(customer), document_words=document,
                                   created_at=now, updated_at=now, updated_by="starter words"))
        session.get(Business, STORE_ID).knowledge_version += 1


def seed_database() -> None:
    """Drop every table, recreate it and load the demo rows."""
    from app.business.knowledge import clear_cache
    engine = get_engine()
    Base.metadata.drop_all(engine)
    init_db()
    with session_scope() as session:
        session.add_all([_business(ACME_ID), _business(STORE_ID)])
        session.flush()
        session.add_all(_acme_rows() + _store_rows())  # SQLAlchemy orders the INSERTs by foreign key
    clear_cache()
    _import_starter_documents()
    _add_demo_words()


def seed_if_empty() -> bool:
    """Load demo rows only when there are no customers yet. Returns True if it seeded."""
    init_db()
    with session_scope() as session:
        if session.query(Customer).first() is not None:
            return False
    seed_database()
    return True


# ---------- bringing older demo databases up to date (demo mode only) ----------

def ensure_demo_passwords() -> int:
    """Give the demo accounts their demo password if they have none (databases made before login)."""
    with session_scope() as session:
        missing = [c for c in session.query(Customer).filter(Customer.id.in_(DEMO_ACCOUNTS)).all()
                   if not c.password_hash]
        for c in missing:
            c.password_hash = _demo_password_hash()
        return len(missing)


def ensure_demo_staff() -> bool:
    """Add the demo team account to databases made before the staff console, and make it AcmeCloud's
    owner if AcmeCloud has none. Returns True if anything changed."""
    with session_scope() as session:
        if session.get(Business, ACME_ID) is None:
            return False
        hina = session.get(Customer, DEMO_STAFF["id"])
        if hina is None:
            if session.query(Customer).filter(func.lower(Customer.email) == DEMO_STAFF["email"]).first():
                return False                      # someone already uses that email; leave it alone
            session.add(Customer(id=DEMO_STAFF["id"], business_id=ACME_ID, name=DEMO_STAFF["name"],
                                 email=DEMO_STAFF["email"], plan="Staff", role="owner",
                                 password_hash=_demo_password_hash()))
            return True
        has_owner = session.query(Customer).filter(Customer.business_id == ACME_ID,
                                                   Customer.role == "owner").first() is not None
        if hina.business_id == ACME_ID and hina.role == "staff" and not has_owner:
            hina.role = "owner"
            return True
        return False


def ensure_demo_store() -> bool:
    """Add the Neel Threads demo store to databases made before businesses existed. Returns True if added."""
    from app.business.knowledge import import_folder
    with session_scope() as session:
        if session.get(Business, STORE_ID) is not None:
            return False
        if session.query(Business).filter(Business.slug == DEMO_BUSINESSES[STORE_ID]["slug"]).first():
            return False
        rows = _store_rows()
        ids = [r.id for r in rows]
        if any(session.get(type(r), r.id) is not None for r in rows):
            logger.warning("Not adding the demo store: one of %s is already used", ", ".join(ids))
            return False
        if session.query(Customer).filter(func.lower(Customer.email) == DEMO_STORE_OWNER["email"]).first():
            return False
        session.add(_business(STORE_ID))
        session.flush()
        session.add_all(rows)
    try:
        import_folder(STORE_ID, STORE_KNOWLEDGE_DIR)
    except FileNotFoundError:
        logger.warning("Demo store documents are missing: %s", STORE_KNOWLEDGE_DIR)
    return True


def ensure_demo_words() -> bool:
    """Give the demo store its example word rules when an older database gets the word-rules table (v2.5).
    Only then: rules an owner deletes later stay deleted. Returns True if added."""
    if "search_words" not in connection.created_tables:
        return False
    with session_scope() as session:
        if session.get(Business, STORE_ID) is None:
            return False
        if session.query(SearchWord).filter(SearchWord.business_id == STORE_ID).first() is not None:
            return False
    _add_demo_words()
    return True


# Demo payments added after the first release. Older demo databases get them on startup (demo mode only).
LATER_DEMO_PAYMENTS = (
    dict(id="PAY-5004", customer_id="CUS-1002", order_id="ORD-1035", amount=2500.00,
         status="Duplicate", transaction_id="TXN-9002"),
)


def ensure_demo_payments() -> int:
    """Add demo payments missing from an older demo database. Returns how many were added.

    Only touches the demo customer's own demo order, and never re-adds a payment that exists
    (so a duplicate that was already refunded stays refunded).
    """
    added = 0
    with session_scope() as session:
        for row in LATER_DEMO_PAYMENTS:
            order = session.get(Order, row["order_id"])
            if order is None or order.customer_id != row["customer_id"]:
                continue
            if session.get(Payment, row["id"]) is not None:
                continue
            if session.query(Payment).filter_by(transaction_id=row["transaction_id"]).first() is not None:
                continue
            session.add(Payment(**row))
            added += 1
    return added


if __name__ == "__main__":
    seed_database()
    print(f"Database seeded at {get_engine().url.render_as_string(hide_password=True)}")
