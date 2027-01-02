"""Small, explicit schema upgrades for databases created by older versions of the app.

`create_all` creates missing tables but never adds columns to existing ones, so a database made
before a feature existed would lack its columns. This adds them in place, keeping all data.
(For bigger schema changes, switch to Alembic.)
"""
import logging
from typing import List

from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine

logger = logging.getLogger(__name__)

# Databases made before businesses existed hold one company's data (the AcmeCloud demo). On upgrade it
# becomes this business, and its documents are imported from KNOWLEDGE_DIR on the next start.
LEGACY_BUSINESS = {"id": "BIZ-1001", "slug": "acmecloud", "name": "AcmeCloud", "bot_name": "Acme Assistant",
                   "about": "AcmeCloud sells cloud software plans (Free, Pro, Enterprise) with an API for developers.",
                   "currency": "USD"}
IMPORT_KNOWLEDGE_FOLDER = -1   # businesses.knowledge_version value meaning "import KNOWLEDGE_DIR on startup"
# Tables whose rows belong to a customer, and so to the customer's business.
CUSTOMER_OWNED = ("orders", "payments", "tickets", "pending_actions", "conversation_updates", "guardrail_events")

# table -> {column: DDL}. Only ever add to this; never remove or rename.
NEW_COLUMNS = {
    "customers": {                       # sign-in (v1.5), businesses (v2.0), email links (v2.1)
        "business_id": "VARCHAR",
        "disabled_at": "TIMESTAMP",
        "email_verified_at": "TIMESTAMP",
        "password_hash": "VARCHAR",
        "role": "VARCHAR NOT NULL DEFAULT 'customer'",
        "failed_logins": "INTEGER NOT NULL DEFAULT 0",
        "locked_until": "TIMESTAMP",
        "last_login_at": "TIMESTAMP",
        "token_version": "INTEGER NOT NULL DEFAULT 0",
        "phone": "VARCHAR",              # order import (v2.8)
    },
    "tickets": {                         # staff console (v1.8)
        "thread_id": "VARCHAR",
        "closed_at": "TIMESTAMP",
        "business_id": "VARCHAR",
    },
    **{table: {"business_id": "VARCHAR"} for table in CUSTOMER_OWNED if table not in ("tickets", "orders")},
    "orders": {                          # businesses (v2.0), order import (v2.8)
        "business_id": "VARCHAR",
        "number": "VARCHAR",
        "items": "VARCHAR",
        "courier": "VARCHAR",
        "tracking_number": "VARCHAR",
        "payment_status": "VARCHAR",
        "updated_at": "TIMESTAMP",
        "import_id": "INTEGER",
    },
    "businesses": {                      # owner email confirmation (v2.1), weekly summary email (v2.6), visitor sign-in (v2.7)
        "verified_at": "TIMESTAMP",
        "weekly_email": "BOOLEAN NOT NULL DEFAULT TRUE",
        "weekly_email_at": "TIMESTAMP",
        "guest_chat": "BOOLEAN NOT NULL DEFAULT TRUE",       # v2.7
        "code_sign_in": "BOOLEAN NOT NULL DEFAULT TRUE",
    },
}
CUSTOMER_COLUMNS = NEW_COLUMNS["customers"]


def ensure_schema(engine: Engine) -> List[str]:
    """Add any missing columns and indexes. Returns the columns added, as "table.column"."""
    insp = inspect(engine)
    tables = set(insp.get_table_names())
    added = []
    with engine.begin() as conn:
        for table, columns in NEW_COLUMNS.items():
            if table not in tables:
                continue
            existing = {c["name"] for c in insp.get_columns(table)}
            for name, ddl in columns.items():
                if name not in existing:
                    conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}"))
                    added.append(f"{table}.{name}")
    if "businesses.verified_at" in added:
        with engine.begin() as conn:   # businesses from before email confirmation existed stay open
            conn.execute(text("UPDATE businesses SET verified_at = CURRENT_TIMESTAMP WHERE verified_at IS NULL"))
    if "customers" in tables:
        if "businesses" not in tables:          # ensure_schema run on its own, without create_all first
            from app.database.models import Business
            Business.__table__.create(engine, checkfirst=True)
        _assign_businesses(engine, tables)
        with engine.begin() as conn:
            # Emails were unique across the whole database; now they're unique within each business,
            # so the same person can be a customer of two shops.
            conn.execute(text("DROP INDEX IF EXISTS ix_customers_email_lower"))
        try:
            with engine.begin() as conn:  # one account per email address per business, ignoring case
                conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ix_customers_business_email "
                                  "ON customers (business_id, lower(email))"))
        except Exception as exc:  # e.g. two customers already share an email
            logger.warning("Could not create the unique email index: %s", exc)
    if "tickets" in tables:
        with engine.begin() as conn:
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_tickets_thread_id ON tickets (thread_id)"))
    if "orders" in tables:
        with engine.begin() as conn:   # orders from before v2.8 are known by their ID (ORD-1034)
            conn.execute(text("UPDATE orders SET number = id WHERE number IS NULL"))
            conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS uq_orders_business_number "
                              "ON orders (business_id, number)"))
    if "customers" in tables:
        with engine.begin() as conn:
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_customers_business_phone ON customers (business_id, phone)"))
    with engine.begin() as conn:   # same names create_all gives them, so new databases aren't indexed twice
        for table in ("customers", *CUSTOMER_OWNED):
            if table in tables:
                conn.execute(text(f"CREATE INDEX IF NOT EXISTS ix_{table}_business_id ON {table} (business_id)"))
    if added:
        logger.info("Upgraded the database: added %s", ", ".join(added))
    return added


def _assign_businesses(engine: Engine, tables: set) -> None:
    """Give rows from before businesses existed a business: accounts go to the legacy business (created if
    needed), and their orders, payments, tickets etc. follow their customer."""
    with engine.begin() as conn:
        orphans = conn.execute(text("SELECT COUNT(*) FROM customers WHERE business_id IS NULL")).scalar()
        if orphans:
            business_id = conn.execute(text("SELECT id FROM businesses ORDER BY created_at, id LIMIT 1")).scalar()
            if business_id is None:
                b = LEGACY_BUSINESS
                conn.execute(text(
                    "INSERT INTO businesses (id, slug, name, bot_name, about, tone, greeting, currency, "
                    "knowledge_version, verified_at, created_at, updated_at) VALUES (:id, :slug, :name, :bot_name, "
                    ":about, 'friendly', '', :currency, :version, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, "
                    "CURRENT_TIMESTAMP)"),
                    {**b, "version": IMPORT_KNOWLEDGE_FOLDER})
                business_id = b["id"]
                logger.info("Upgraded the database: existing data now belongs to business %s (%s)",
                            b["name"], b["slug"])
            conn.execute(text("UPDATE customers SET business_id = :b WHERE business_id IS NULL"),
                         {"b": business_id})
        for table in CUSTOMER_OWNED:
            if table in tables:
                conn.execute(text(
                    f"UPDATE {table} SET business_id = (SELECT c.business_id FROM customers c "
                    f"WHERE c.id = {table}.customer_id) WHERE business_id IS NULL AND customer_id IS NOT NULL"))
