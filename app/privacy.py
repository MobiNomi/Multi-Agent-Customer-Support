"""Customers' data: download it, delete it, and delete old chats automatically.

- export_customer: everything the system keeps about one customer, as one JSON-ready dict.
- delete_customer: the customer's account is closed and their personal data deleted. Past orders and
  payments stay with the business for its accounts, without the name or email.
- cleanup: run once a day. Deletes chats nobody has written in for CHAT_RETENTION_DAYS (0 = keep them),
  old guardrail and email records, missed searches nobody repeated, and long-dead email links.

Chats live in the conversation memory (the LangGraph checkpointer). The `conversations` table remembers
which chats exist, who they belong to and when they were last used, so they can be found again.
"""
import logging
from datetime import timedelta
from typing import Dict, Iterable, List, Optional

from app.auth import visitors
from app.business import insights
from app.business.orders import order_facts
from app.config import get_settings
from app.database.connection import session_scope
from app.database.models import (STAFF_ROLES, AccountLink, Business, Conversation, ConversationUpdate, Customer,
                                 EmailLog, GuardrailEvent, MissedSearch, Order, Payment, PendingAction,
                                 SupportTicket, TicketReply, utcnow_naive)

logger = logging.getLogger(__name__)

OPEN_REQUESTS = ("awaiting_customer", "awaiting_staff")
DEAD_LINKS_KEPT_DAYS = 30


def _iso(dt) -> Optional[str]:
    return dt.isoformat(timespec="seconds") if dt else None


# ---------- knowing which chats exist ----------

def touch(thread_id: str, customer_id: str, business_id: Optional[str]) -> None:
    """Note that a chat was used just now (called on every message)."""
    now = utcnow_naive()
    with session_scope() as s:
        row = s.get(Conversation, thread_id)
        if row is None:
            s.add(Conversation(thread_id=thread_id, customer_id=customer_id, business_id=business_id,
                               started_at=now, last_message_at=now))
        else:
            row.last_message_at = now


def backfill(checkpointer) -> int:
    """Chats saved before the conversations table existed: find them in the conversation memory, once."""
    with session_scope() as s:
        if s.query(Conversation.thread_id).first() is not None:
            return 0
    last_used: Dict[str, str] = {}
    for item in checkpointer.list(None):
        thread_id = item.config["configurable"]["thread_id"]
        ts = item.checkpoint.get("ts") or ""
        last_used[thread_id] = max(last_used.get(thread_id, ""), ts)
    added = 0
    from datetime import datetime
    with session_scope() as s:
        for thread_id, ts in last_used.items():
            customer = s.get(Customer, thread_id.split(":", 1)[0])
            if customer is None:
                continue
            try:
                when = datetime.fromisoformat(ts).replace(tzinfo=None) if ts else utcnow_naive()
            except ValueError:
                when = utcnow_naive()
            s.add(Conversation(thread_id=thread_id, customer_id=customer.id, business_id=customer.business_id,
                               started_at=when, last_message_at=when))
            added += 1
    return added


def _delete_chats(checkpointer, thread_ids: Iterable[str]) -> int:
    count = 0
    for thread_id in thread_ids:
        try:
            checkpointer.delete_thread(thread_id)
        except Exception:
            logger.exception("Could not delete chat %s from the conversation memory", thread_id)
            continue
        count += 1
    return count


# ---------- download my data ----------

def export_customer(customer_id: str, graph) -> dict:
    """Everything kept about one customer. `graph` reads the chats from the conversation memory."""
    from app.api.conversation import thread_messages
    with session_scope() as s:
        c = s.get(Customer, customer_id)
        if c is None:
            raise LookupError("No such customer")
        business = s.get(Business, c.business_id)
        data = {
            "exported_at": _iso(utcnow_naive()) + "Z",
            "about": "Everything this support system keeps about you. Times are in UTC.",
            "business": {"name": business.name if business else None,
                         "help_page": f"/b/{business.slug}" if business else None},
            "account": {"id": c.id, "name": c.name, "email": c.email, "phone": c.phone, "plan": c.plan,
                        "created_at": _iso(c.created_at), "email_confirmed": c.email_verified_at is not None,
                        "last_sign_in": _iso(c.last_login_at)},
            "orders": [
                {**order_facts(o), "created_at": _iso(o.created_at),
                 "payments": [{"transaction_id": p.transaction_id, "amount": p.amount, "status": p.status,
                               "created_at": _iso(p.created_at)} for p in o.payments]}
                for o in s.query(Order).filter(Order.customer_id == c.id).order_by(Order.created_at)],
            "tickets": [
                {"ticket_id": t.id, "category": t.category, "priority": t.priority, "status": t.status,
                 "description": t.description, "created_at": _iso(t.created_at), "closed_at": _iso(t.closed_at),
                 "replies": [{"from": r.author, "message": r.body, "at": _iso(r.created_at)} for r in t.replies]}
                for t in s.query(SupportTicket).filter(SupportTicket.customer_id == c.id)
                .order_by(SupportTicket.created_at)],
            "requests": [
                {"id": a.id, "kind": a.kind, "summary": a.summary, "status": a.status, "reason": a.reason,
                 "created_at": _iso(a.created_at), "resolved_at": _iso(a.resolved_at),
                 "note_from_support": a.resolution_note}
                for a in s.query(PendingAction).filter(PendingAction.customer_id == c.id)
                .order_by(PendingAction.created_at)],
            "ratings": insights.export_customer(s, c.id),
        }
        chats = [(r.thread_id, r.started_at, r.last_message_at)
                 for r in s.query(Conversation).filter(Conversation.customer_id == c.id)
                 .order_by(Conversation.started_at)]
    data["chats"] = []
    for thread_id, started, last in chats:
        log, _ = thread_messages(graph, thread_id)
        data["chats"].append({
            "started_at": _iso(started), "last_message_at": _iso(last),
            "messages": [{k: m[k] for k in ("role", "content", "author", "created_at") if m.get(k) is not None}
                         for m in log]})
    return data


# ---------- delete my account ----------

def delete_customer(customer_id: str, checkpointer) -> Dict[str, int]:
    """Close a customer's account and delete their personal data. Returns what was deleted.

    Deleted: chats, tickets and their replies, requests still waiting, email-change requests, chat updates,
    guardrail records, email links and the record of emails sent to them. Their questions, replies and rating
    comments on the owner's dashboard are blanked (the counts stay, linked to nobody). The account row stays,
    without a name, email or password, because the business keeps past orders and payments (and decided
    refunds) for its accounts. Raises LookupError for unknown or team accounts.
    """
    with session_scope() as s:
        c = s.get(Customer, customer_id)
        if c is None or (c.role or "customer") in STAFF_ROLES:
            raise LookupError("No such customer")
        prefix = f"{c.id}:"
        threads = {r.thread_id for r in s.query(Conversation).filter(Conversation.customer_id == c.id)}
        for model in (ConversationUpdate, SupportTicket, PendingAction):
            threads |= {t for (t,) in s.query(model.thread_id).filter(model.customer_id == c.id) if t}
        threads = {t for t in threads if t.startswith(prefix)}     # never anyone else's chat
    counts = {"chats": _delete_chats(checkpointer, sorted(threads))}

    with session_scope() as s:
        c = s.get(Customer, customer_id)
        ticket_ids = [t for (t,) in s.query(SupportTicket.id).filter(SupportTicket.customer_id == c.id)]
        if ticket_ids:
            s.query(TicketReply).filter(TicketReply.ticket_id.in_(ticket_ids)).delete(synchronize_session=False)
        counts["tickets"] = s.query(SupportTicket).filter(SupportTicket.customer_id == c.id) \
            .delete(synchronize_session=False)
        requests = s.query(PendingAction).filter(PendingAction.customer_id == c.id)
        counts["requests"] = requests.filter((PendingAction.status.in_(OPEN_REQUESTS))
                                             | (PendingAction.kind == "update_email")) \
            .delete(synchronize_session=False)
        for kept in s.query(PendingAction).filter(PendingAction.customer_id == c.id):
            kept.reason = ""                         # the customer's own words; the decision itself stays
        s.query(Conversation).filter(Conversation.customer_id == c.id).delete(synchronize_session=False)
        s.query(ConversationUpdate).filter(ConversationUpdate.customer_id == c.id).delete(synchronize_session=False)
        s.query(GuardrailEvent).filter(GuardrailEvent.customer_id == c.id).delete(synchronize_session=False)
        s.query(AccountLink).filter(AccountLink.customer_id == c.id).delete(synchronize_session=False)
        insights.forget_customer(s, c.id)     # dashboard counts stay; their words and the link to them go
        s.query(EmailLog).filter(EmailLog.business_id == c.business_id, EmailLog.to_address == c.email) \
            .delete(synchronize_session=False)
        c.name = "Deleted customer"
        c.email = f"deleted-{c.id.lower()}@deleted.invalid"
        c.phone = None
        c.password_hash = None
        c.token_version = (c.token_version or 0) + 1            # signs them out everywhere
        c.disabled_at = utcnow_naive()
        c.email_verified_at = c.last_login_at = c.locked_until = None
        c.failed_logins = 0
        counts["orders_kept"] = s.query(Order).filter(Order.customer_id == c.id).count()
        counts["payments_kept"] = s.query(Payment).filter(Payment.customer_id == c.id).count()
    logger.info("Customer %s deleted their account: %s", customer_id, counts)
    return counts


# ---------- automatic clean-up ----------

def delete_old_chats(checkpointer, days: int) -> int:
    """Delete chats nobody has written in for `days` days, with their chat updates."""
    if days <= 0:
        return 0
    cutoff = utcnow_naive() - timedelta(days=days)
    with session_scope() as s:
        old = [t for (t,) in s.query(Conversation.thread_id).filter(Conversation.last_message_at < cutoff)]
    deleted = _delete_chats(checkpointer, old)
    with session_scope() as s:
        for chunk in (old[i:i + 500] for i in range(0, len(old), 500)):
            s.query(ConversationUpdate).filter(ConversationUpdate.thread_id.in_(chunk)) \
                .delete(synchronize_session=False)
            s.query(Conversation).filter(Conversation.thread_id.in_(chunk)).delete(synchronize_session=False)
    return deleted


def cleanup(checkpointer, days: Optional[int] = None) -> Dict[str, int]:
    """The daily clean-up. Returns how many of each thing were deleted."""
    days = get_settings().chat_retention_days if days is None else days
    counts = {"chats": delete_old_chats(checkpointer, days)}
    now = utcnow_naive()
    with session_scope() as s:
        if days > 0:
            cutoff = now - timedelta(days=days)
            counts["guardrail_events"] = s.query(GuardrailEvent).filter(GuardrailEvent.created_at < cutoff) \
                .delete(synchronize_session=False)
            counts["email_log"] = s.query(EmailLog).filter(EmailLog.created_at < cutoff) \
                .delete(synchronize_session=False)
            counts["missed_searches"] = s.query(MissedSearch).filter(MissedSearch.last_seen < cutoff) \
                .delete(synchronize_session=False)
            counts["chat_turns"] = insights.delete_old(s, cutoff)
    with session_scope() as s:      # whatever the retention: expired codes, and guests whose chats are gone
        counts["sign_in_codes"], counts["guests"] = visitors.delete_old(s)
        counts["dead_links"] = s.query(AccountLink).filter(
            AccountLink.expires_at < now - timedelta(days=DEAD_LINKS_KEPT_DAYS)).delete(synchronize_session=False)
    if any(counts.values()):
        logger.info("Clean-up (chats kept %s): %s", f"{days} days" if days else "forever", counts)
    return counts


def threads_of(customer_id: str) -> List[str]:
    with session_scope() as s:
        return [t for (t,) in s.query(Conversation.thread_id).filter(Conversation.customer_id == customer_id)]
