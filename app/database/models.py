from datetime import datetime, timezone
from sqlalchemy import (Boolean, Column, DateTime, Float, ForeignKey, Index, Integer, String, Text,
                        UniqueConstraint, event, true)
from sqlalchemy.orm import Session, declarative_base, relationship

Base = declarative_base()


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def utcnow_naive() -> datetime:
    """Current UTC time without a timezone, which is how SQLite gives datetimes back."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Business(Base):
    """One company using the system. Every customer, staff member, order and chat belongs to one business,
    and nothing is ever shown across businesses."""
    __tablename__ = "businesses"

    id = Column(String, primary_key=True)                    # e.g. BIZ-1001
    slug = Column(String, nullable=False, unique=True)       # in the chat link: /b/<slug>
    name = Column(String, nullable=False)                    # "AcmeCloud"
    bot_name = Column(String, nullable=False, default="Support assistant")
    about = Column(String, nullable=False, default="")       # what the business sells, in a sentence or two
    tone = Column(String, nullable=False, default="friendly")  # friendly, formal or brief
    greeting = Column(String, nullable=False, default="")    # first line customers see in the chat
    support_email = Column(String, nullable=True)
    currency = Column(String, nullable=False, default="USD")  # USD, PKR, ...
    knowledge_version = Column(Integer, nullable=False, default=0)  # bumped on every document change
    verified_at = Column(DateTime, nullable=True)            # owner confirmed their email; the help page is open
    weekly_email = Column(Boolean, nullable=False, default=True, server_default=true())  # weekly summary email
    guest_chat = Column(Boolean, nullable=False, default=True, server_default=true())    # visitors ask without an account
    code_sign_in = Column(Boolean, nullable=False, default=True, server_default=true())  # order number + emailed code
    weekly_email_at = Column(DateTime, nullable=True)        # when the last one went out (or the clock started)
    created_at = Column(DateTime, default=utcnow_naive)
    updated_at = Column(DateTime, default=utcnow_naive)


class KnowledgeDoc(Base):
    """A help document a business uploaded (policy, FAQ, price list). The assistant answers from these."""
    __tablename__ = "knowledge_docs"
    __table_args__ = (UniqueConstraint("business_id", "doc_id", name="uq_knowledge_docs_business_doc"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    business_id = Column(String, ForeignKey("businesses.id"), nullable=False, index=True)
    doc_id = Column(String, nullable=False)                  # short name, e.g. "refund-policy"
    title = Column(String, nullable=False)
    category = Column(String, nullable=False, default="general")
    body = Column(Text, nullable=False)                      # markdown or plain text
    source = Column(String, nullable=False, default="editor")  # file name it came from, or "editor"
    created_at = Column(DateTime, default=utcnow_naive)
    updated_at = Column(DateTime, default=utcnow_naive)
    updated_by = Column(String, nullable=True)               # name of whoever saved it last


class SearchWord(Base):
    """An owner's word rule: when a customer's search uses one of these words, also search for the word the
    documents use ("car, gari, automobile" -> "vehicle"). See app/business/words.py."""
    __tablename__ = "search_words"
    __table_args__ = (UniqueConstraint("business_id", "document_words", name="uq_search_words_business_doc"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    business_id = Column(String, ForeignKey("businesses.id"), nullable=False, index=True)
    customer_words = Column(Text, nullable=False)            # one word or short phrase per line, lowercase
    document_words = Column(String, nullable=False)          # lowercase: "vehicle"
    created_at = Column(DateTime, default=utcnow_naive)
    updated_at = Column(DateTime, default=utcnow_naive)
    updated_by = Column(String, nullable=True)


class MissedSearch(Base):
    """A search the assistant made for a customer that found nothing in the business's documents, so the
    owner can add a word rule or a document. Counted per search text; never linked to a customer, and
    numbers and email addresses in it are masked."""
    __tablename__ = "missed_searches"
    __table_args__ = (UniqueConstraint("business_id", "query", name="uq_missed_searches_business_query"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    business_id = Column(String, ForeignKey("businesses.id"), nullable=False, index=True)
    query = Column(String, nullable=False)                   # lowercase, e.g. "car delivery time"
    times = Column(Integer, nullable=False, default=1)
    first_seen = Column(DateTime, default=utcnow_naive)
    last_seen = Column(DateTime, default=utcnow_naive, index=True)
    dismissed_at = Column(DateTime, nullable=True)           # the owner hid it; it stays hidden


class SignInCode(Base):
    """A 6-digit sign-in code emailed to the customer who owns an order (app/auth/codes.py). The ID is the
    random "challenge" the browser holds; the code itself is stored only as a keyed hash. A challenge
    whose order and email didn't match has no customer and no code, and fails like a wrong code."""
    __tablename__ = "sign_in_codes"

    id = Column(String, primary_key=True)
    business_id = Column(String, ForeignKey("businesses.id"), nullable=False, index=True)
    customer_id = Column(String, ForeignKey("customers.id"), nullable=True, index=True)
    code_hash = Column(String, nullable=True)
    created_at = Column(DateTime, default=utcnow_naive, index=True)
    expires_at = Column(DateTime, nullable=False)
    attempts = Column(Integer, nullable=False, default=0)
    used_at = Column(DateTime, nullable=True)


class ChatTurn(Base):
    """One customer message and how the assistant handled it, for the owner's dashboard (app/business/
    insights.py). The question and reply are short copies, kept and deleted like the chat they come from."""
    __tablename__ = "chat_turns"
    __table_args__ = (Index("ix_chat_turns_business_created", "business_id", "created_at"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    business_id = Column(String, ForeignKey("businesses.id"), nullable=False)
    customer_id = Column(String, nullable=True, index=True)  # emptied when the customer deletes their account
    thread_id = Column(String, nullable=True, index=True)
    message_id = Column(String, nullable=True, index=True)   # the reply's ID in the conversation memory
    created_at = Column(DateTime, default=utcnow_naive)
    desk = Column(String, nullable=True)                     # billing_agent, ..., human_escalation, guardrail
    outcome = Column(String, nullable=False)                 # answered, action, no_answer, handoff, blocked, chat
    duration_ms = Column(Integer, nullable=True)
    question = Column(Text, nullable=True)                   # with card numbers etc. already hidden
    reply = Column(Text, nullable=True)
    reviewed_at = Column(DateTime, nullable=True)            # the owner marked it as looked at


class ReplyFeedback(Base):
    """A customer's thumbs up (1) or down (-1) on one reply, with an optional comment."""
    __tablename__ = "reply_feedback"

    id = Column(Integer, primary_key=True, autoincrement=True)
    turn_id = Column(Integer, ForeignKey("chat_turns.id"), nullable=False, unique=True)
    business_id = Column(String, ForeignKey("businesses.id"), nullable=False, index=True)
    customer_id = Column(String, nullable=True, index=True)
    rating = Column(Integer, nullable=False)
    comment = Column(String, nullable=True)
    created_at = Column(DateTime, default=utcnow_naive)
    updated_at = Column(DateTime, default=utcnow_naive, index=True)


def _business_fk():
    return Column(String, ForeignKey("businesses.id"), nullable=True, index=True)


class Customer(Base):
    __tablename__ = "customers"
    __table_args__ = (Index("ix_customers_business_phone", "business_id", "phone"),)

    id = Column(String, primary_key=True)  # e.g. CUS-1001
    business_id = _business_fk()           # always set; nullable only so older databases can be upgraded
    name = Column(String, nullable=False)
    email = Column(String, nullable=False)  # customers imported with only a phone get ...@no-email.invalid
    phone = Column(String, nullable=True)   # "+923001234567", from an order import
    plan = Column(String, default="Pro")    # Free, Pro, Enterprise
    created_at = Column(DateTime, default=utcnow)

    # Login. Passwords are stored only as Argon2 hashes, never in plain text.
    password_hash = Column(String, nullable=True)            # None = this customer can't sign in yet
    role = Column(String, nullable=False, default="customer", server_default="customer")
    failed_logins = Column(Integer, nullable=False, default=0, server_default="0")
    locked_until = Column(DateTime, nullable=True)           # naive UTC
    last_login_at = Column(DateTime, nullable=True)          # naive UTC
    token_version = Column(Integer, nullable=False, default=0, server_default="0")  # bump to sign out everywhere
    disabled_at = Column(DateTime, nullable=True)            # staff removed from the team can't sign in
    email_verified_at = Column(DateTime, nullable=True)      # clicked a link we emailed them

    business = relationship("Business")
    orders = relationship("Order", back_populates="customer")
    tickets = relationship("SupportTicket", back_populates="customer")


class Order(Base):
    """An order. `number` is what the customer sees on their receipt ("1001" for Shopify's #1001, "ORD-2001"),
    unique within the business; `id` is internal. Demo orders use their number as their ID; imported orders
    get a random one, so two shops can both have order 1001. See app/business/orders.py."""
    __tablename__ = "orders"
    __table_args__ = (Index("uq_orders_business_number", "business_id", "number", unique=True),)

    id = Column(String, primary_key=True)  # e.g. ORD-1034, or ORD-7F3A2B1C9D04 for an imported order
    business_id = _business_fk()
    number = Column(String, nullable=True)  # always set (filled from the ID if left empty); nullable for upgrades
    customer_id = Column(String, ForeignKey("customers.id"), nullable=False)
    amount = Column(Float, nullable=False)
    status = Column(String, nullable=False) # Processing, Delivered, Cancelled, or the shop's own word ("Dispatched")
    created_at = Column(DateTime, default=utcnow)
    items = Column(String, nullable=True)            # "2 x Lawn suit (blue), 1 x Dupatta"
    courier = Column(String, nullable=True)          # TCS, Leopards, ...
    tracking_number = Column(String, nullable=True)
    payment_status = Column(String, nullable=True)   # Paid, Cash on delivery, Refunded, ...
    updated_at = Column(DateTime, nullable=True)     # last changed by an import
    import_id = Column(Integer, nullable=True)       # the import that last changed it

    customer = relationship("Customer", back_populates="orders")
    payments = relationship("Payment", back_populates="order")


class OrderImport(Base):
    """One orders file an owner imported in the setup panel (app/business/order_import.py)."""
    __tablename__ = "order_imports"

    id = Column(Integer, primary_key=True, autoincrement=True)
    business_id = Column(String, ForeignKey("businesses.id"), nullable=False, index=True)
    file_name = Column(String, nullable=False)
    created_at = Column(DateTime, default=utcnow_naive)
    created_by = Column(String, nullable=True)       # the owner's name
    rows = Column(Integer, nullable=False, default=0)
    orders_added = Column(Integer, nullable=False, default=0)
    orders_updated = Column(Integer, nullable=False, default=0)
    orders_unchanged = Column(Integer, nullable=False, default=0)
    customers_added = Column(Integer, nullable=False, default=0)
    skipped = Column(Integer, nullable=False, default=0)


class Payment(Base):
    __tablename__ = "payments"

    id = Column(String, primary_key=True)  # e.g. PAY-5001
    business_id = _business_fk()
    customer_id = Column(String, ForeignKey("customers.id"), nullable=False)
    order_id = Column(String, ForeignKey("orders.id"), nullable=False)
    amount = Column(Float, nullable=False)
    status = Column(String, nullable=False) # Successful, Refunded, Duplicate
    transaction_id = Column(String, nullable=False)
    created_at = Column(DateTime, default=utcnow)

    order = relationship("Order", back_populates="payments")


class SupportTicket(Base):
    __tablename__ = "tickets"

    id = Column(String, primary_key=True)  # e.g. TCK-9001
    business_id = _business_fk()
    customer_id = Column(String, ForeignKey("customers.id"), nullable=False)
    category = Column(String, nullable=False)  # Billing, Technical, General
    priority = Column(String, default="Medium")  # Low, Medium, High, Urgent
    status = Column(String, default="Open")    # Open, Escalated, Closed
    description = Column(String, nullable=False)
    created_at = Column(DateTime, default=utcnow)
    thread_id = Column(String, nullable=True, index=True)   # the chat it came from, so staff replies reach it
    closed_at = Column(DateTime, nullable=True)

    customer = relationship("Customer", back_populates="tickets")
    replies = relationship("TicketReply", back_populates="ticket", order_by="TicketReply.id")


class TicketReply(Base):
    """A message a staff member wrote on a ticket."""
    __tablename__ = "ticket_replies"
    id = Column(Integer, primary_key=True, autoincrement=True)
    ticket_id = Column(String, ForeignKey("tickets.id"), nullable=False, index=True)
    staff_id = Column(String, nullable=False)
    author = Column(String, nullable=False)
    body = Column(String, nullable=False)
    created_at = Column(DateTime, default=utcnow_naive)

    ticket = relationship("SupportTicket", back_populates="replies")


class PendingAction(Base):
    """Something the assistant proposed that changes the account (refund, email change, cancellation).

    Nothing happens until the customer confirms it. Refunds also need a staff member's approval.
    Status: awaiting_customer -> (awaiting_staff ->) processing -> completed | failed,
            or cancelled (by the customer), expired (not confirmed in time), rejected (by staff).
    """
    __tablename__ = "pending_actions"
    id = Column(String, primary_key=True)                     # e.g. ACT-1A2B3C4D
    business_id = _business_fk()
    customer_id = Column(String, ForeignKey("customers.id"), nullable=False, index=True)
    thread_id = Column(String, nullable=True, index=True)     # the chat where it was proposed
    kind = Column(String, nullable=False)                     # refund, update_email, cancel_order
    subject = Column(String, nullable=False)                  # what it acts on: TXN-8922, ORD-1035, "email"
    status = Column(String, nullable=False, index=True)
    summary = Column(String, nullable=False)
    reason = Column(String, nullable=False, default="")
    payload = Column(String, nullable=False, default="{}")    # JSON with what the executor needs
    amount = Column(Float, nullable=True)
    requires_staff = Column(Boolean, nullable=False, default=False)
    parent_id = Column(String, nullable=True)                 # e.g. the cancellation that created this refund
    created_at = Column(DateTime, default=utcnow_naive, index=True)
    expires_at = Column(DateTime, nullable=True)
    confirmed_at = Column(DateTime, nullable=True)
    resolved_at = Column(DateTime, nullable=True)
    resolved_by = Column(String, nullable=True)               # staff ID, or "customer" / "system"
    resolution_note = Column(String, nullable=True)           # staff note or rejection reason
    result = Column(String, nullable=True)                    # what the executor did, or why it failed


class ConversationUpdate(Base):
    """A message for the customer's chat that didn't come from the assistant.

    Staff decisions and replies, and the outcome of confirmed actions. The chat page polls for these,
    and they are copied into the conversation memory before the customer's next message.
    """
    __tablename__ = "conversation_updates"
    id = Column(Integer, primary_key=True, autoincrement=True)
    business_id = _business_fk()
    thread_id = Column(String, nullable=False, index=True)
    customer_id = Column(String, ForeignKey("customers.id"), nullable=False)
    kind = Column(String, nullable=False)          # action_submitted, action_completed, staff_approved, ...
    author = Column(String, nullable=True)         # staff member's name; empty for automatic updates
    body = Column(String, nullable=False)
    action_id = Column(String, nullable=True)
    ticket_id = Column(String, nullable=True)
    created_at = Column(DateTime, default=utcnow_naive)


class Conversation(Base):
    """One chat, so it can be found again: to download a customer's data, delete their account, or delete
    chats nobody has written in for CHAT_RETENTION_DAYS. The messages themselves are in the conversation
    memory (the LangGraph checkpointer), under the same thread ID."""
    __tablename__ = "conversations"
    thread_id = Column(String, primary_key=True)                   # "<customer id>:<session id>"
    business_id = _business_fk()
    customer_id = Column(String, ForeignKey("customers.id"), nullable=False, index=True)
    started_at = Column(DateTime, default=utcnow_naive)
    last_message_at = Column(DateTime, default=utcnow_naive, index=True)


class GuardrailEvent(Base):
    """One row each time a guardrail fires. Never contains the sensitive text itself."""
    __tablename__ = "guardrail_events"
    id = Column(Integer, primary_key=True, autoincrement=True)
    business_id = _business_fk()
    created_at = Column(DateTime, default=utcnow, index=True)
    customer_id = Column(String, index=True, nullable=True)
    thread_id = Column(String, nullable=True)
    stage = Column(String, nullable=False)      # input, router, action, output
    kind = Column(String, nullable=False, index=True)
    detail = Column(String, default="")



class AccountLink(Base):
    """A one-time link we email: reset a password, confirm an email address, or join a team.

    Only a SHA-256 hash of the secret part is stored, so someone who reads the database can't use it.
    Each link works once and expires (see app/auth/links.py).
    """
    __tablename__ = "account_links"
    id = Column(Integer, primary_key=True, autoincrement=True)
    customer_id = Column(String, ForeignKey("customers.id"), nullable=False, index=True)
    purpose = Column(String, nullable=False)          # reset_password, verify_email or invite
    token_hash = Column(String, nullable=False, unique=True)
    created_at = Column(DateTime, default=utcnow_naive)
    expires_at = Column(DateTime, nullable=False)
    used_at = Column(DateTime, nullable=True)         # also set when a newer link replaces it


class EmailLog(Base):
    """Every email the app sends (or tries to). The text is kept only with EMAIL_BACKEND=console, so you can
    open the links locally at /dev/outbox; real emails' contents are never stored."""
    __tablename__ = "email_log"
    id = Column(Integer, primary_key=True, autoincrement=True)
    business_id = Column(String, ForeignKey("businesses.id"), nullable=True, index=True)
    to_address = Column(String, nullable=False)
    subject = Column(String, nullable=False)
    kind = Column(String, nullable=False)             # reset_password, verify_email, invite, ...
    status = Column(String, nullable=False)           # logged (console), sent, failed
    error = Column(String, nullable=True)
    body = Column(Text, nullable=True)
    created_at = Column(DateTime, default=utcnow_naive)


# ---------- every row knows its business ----------

STAFF_ROLES = ("staff", "owner")   # "staff" = support agent; "owner" also manages the business setup


@event.listens_for(Session, "before_flush")
def _fill_business_id(session, flush_context, instances):
    """Rows that belong to a customer (orders, payments, tickets, requests, chat updates) get the customer's
    business automatically, so no code path can forget it. A new account without a business is a bug."""
    pending_customers = {obj.id: obj for obj in session.new if isinstance(obj, Customer)}
    for obj in session.new:
        if isinstance(obj, Order) and not obj.number:
            obj.number = obj.id
    for obj in session.new:
        if isinstance(obj, Customer):
            if obj.business_id is None:
                raise ValueError(f"Account {obj.id} has no business_id")
            continue
        if not hasattr(obj, "business_id") or getattr(obj, "business_id") is not None:
            continue
        customer_id = getattr(obj, "customer_id", None)
        if not customer_id:
            continue
        owner = pending_customers.get(customer_id)
        if owner is None:
            with session.no_autoflush:
                owner = session.get(Customer, customer_id)
        if owner is not None:
            obj.business_id = owner.business_id
