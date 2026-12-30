"""The owner's dashboard: how the assistant handled each customer message, what customers thought of the
replies, numbers for a period, and the weekly summary email.

Every customer message gets one ChatTurn row saying how it ended:
- answered:  the reply cited the business's documents, or the assistant looked at the customer's own records
- action:    the assistant prepared a refund, cancellation or email change for the customer to confirm
- no_answer: the assistant searched the documents but had nothing to cite ("I don't have that information")
- handoff:   the customer was passed to a person (escalation, or a ticket the assistant opened)
- blocked:   a safety check stopped the message (off-topic, unsafe, an attempt to change the assistant)
- verify:    a guest asked about their own order or account, or for a person: asked to sign in first
- chat:      small talk: greetings and thanks, nothing to look up

Questions = answered + action + no_answer + handoff. "Answered by the assistant" = answered + action.
"""
import logging
from collections import Counter
from datetime import datetime, time, timedelta
from typing import Dict, Iterable, List, Optional, Sequence

from app.business.service import format_money
from app.database.connection import session_scope
from app.database.models import (Business, ChatTurn, Customer, GuardrailEvent, PendingAction,
                                 ReplyFeedback, utcnow_naive)
from app.email.service import Email, can_receive  # noqa: F401 - used by the setup API

logger = logging.getLogger(__name__)

QUESTION_OUTCOMES = ("answered", "action", "no_answer", "handoff")
RATEABLE = ("answered", "action", "no_answer")      # the assistant's own answers: not greetings, refusals, handoffs
ACCOUNT_TOOLS = {"get_customer_details", "get_order_payments", "get_my_requests"}
DESKS = ("billing_agent", "technical_agent", "general_agent")
PERIODS = (7, 30, 90)
MAX_QUESTION_CHARS, MAX_REPLY_CHARS, MAX_COMMENT_CHARS = 1000, 1500, 500
LIST_SIZE = 50
STOPPED = ("injection_blocked", "off_topic", "unsafe")
HIDDEN = ("card_masked", "cnic_masked", "password_masked", "cvv_masked", "iban_masked")
CORRECTED = ("citation_removed", "promise_rewritten", "leak_blocked", "internal_names_replaced", "reply_masked",
             "change_not_requested")


class NotFound(LookupError):
    pass


# ---------- recording ----------

def outcome_of(desk: Optional[str], ticket_id: Optional[str], sources: Sequence[str], tools_used: Sequence[dict],
               action_ids: Sequence[str], needs_verification: bool = False) -> str:
    """How one turn ended, from what the graph did (see the module docstring)."""
    if desk == "guardrail":
        return "blocked"
    if needs_verification:
        return "verify"
    if desk == "human_escalation" or ticket_id:
        return "handoff"
    if action_ids:
        return "action"
    names = {t.get("name") for t in tools_used}
    if sources or names & ACCOUNT_TOOLS:
        return "answered"
    if "search_knowledge_base" in names:
        return "no_answer"
    return "chat"


def record_turn(*, business_id: str, customer_id: str, thread_id: str, message_id: Optional[str],
                desk: Optional[str], outcome: str, question: str, reply: str,
                duration_ms: Optional[int] = None) -> Optional[int]:
    """Save one turn. Returns its ID, or None if saving failed (a chat never fails because of this)."""
    try:
        with session_scope() as s:
            row = ChatTurn(business_id=business_id, customer_id=customer_id, thread_id=thread_id,
                           message_id=message_id, desk=desk, outcome=outcome, duration_ms=duration_ms,
                           question=(question or "")[:MAX_QUESTION_CHARS], reply=(reply or "")[:MAX_REPLY_CHARS],
                           created_at=utcnow_naive())
            s.add(row)
            s.flush()
            return row.id
    except Exception:  # noqa: BLE001 - logged and ignored on purpose
        logger.exception("Could not record the chat turn for %s", thread_id)
        return None


# ---------- customers' ratings ----------

def rate(customer_id: str, business_id: str, turn_id: int, rating: int, comment: Optional[str] = None) -> dict:
    """Thumbs up (1), down (-1), or 0 to take a rating back. Only on the customer's own replies."""
    if rating not in (1, -1, 0):
        raise ValueError("rating must be 1, -1 or 0")
    from app.guardrails.sensitive import mask_sensitive
    comment = (comment or "").strip()
    comment = mask_sensitive(comment)[0][:MAX_COMMENT_CHARS] if comment and rating == -1 else None
    now = utcnow_naive()
    with session_scope() as s:
        turn = s.get(ChatTurn, turn_id)
        if (turn is None or turn.customer_id != customer_id or turn.business_id != business_id
                or turn.outcome not in RATEABLE):
            raise NotFound("That reply isn't in your chats.")
        row = s.query(ReplyFeedback).filter(ReplyFeedback.turn_id == turn_id).first()
        if rating == 0:
            if row is not None:
                s.delete(row)
            return {"turn_id": turn_id, "rating": None}
        if row is None:
            row = ReplyFeedback(turn_id=turn_id, business_id=business_id, customer_id=customer_id, created_at=now)
            s.add(row)
        if row.rating != rating:
            turn.reviewed_at = None          # a new thumbs-down shows up on the dashboard again
        row.rating, row.comment, row.updated_at = rating, comment, now
        return {"turn_id": turn_id, "rating": rating}


def replies_for(customer_id: str, message_ids: Iterable[str]) -> Dict[str, dict]:
    """For redrawing a chat: {message_id: {"turn_id", "rating"}} for the customer's own replies."""
    ids = [m for m in message_ids if m]
    if not ids:
        return {}
    with session_scope() as s:
        rows = (s.query(ChatTurn.message_id, ChatTurn.id, ReplyFeedback.rating)
                .outerjoin(ReplyFeedback, ReplyFeedback.turn_id == ChatTurn.id)
                .filter(ChatTurn.customer_id == customer_id, ChatTurn.message_id.in_(ids),
                        ChatTurn.outcome.in_(RATEABLE)).all())
    return {m: {"turn_id": t, "rating": r} for m, t, r in rows}


# ---------- numbers ----------

def _bounds(days: int, tz_minutes: int, now: datetime):
    """The period as UTC datetimes, counted in whole local days ending today, plus the period before it."""
    tz = timedelta(minutes=tz_minutes)
    today = (now + tz).date()
    first = today - timedelta(days=days - 1)
    start = datetime.combine(first, time()) - tz
    return start, start - timedelta(days=days), [first + timedelta(days=i) for i in range(days)], tz


def _share(part: int, whole: int) -> Optional[float]:
    return round(part / whole, 4) if whole else None


def _counts(rows) -> dict:
    out = Counter(r.outcome for r in rows)
    questions = sum(out[o] for o in QUESTION_OUTCOMES)
    answered = out["answered"] + out["action"]
    return {"questions": questions, "answered": answered, "no_answer": out["no_answer"], "handoff": out["handoff"],
            "blocked": out["blocked"], "small_talk": out["chat"], "asked_to_verify": out["verify"],
            "answered_share": _share(answered, questions)}


def summary(business_id: str, days: int = 7, tz_minutes: int = 0, now: Optional[datetime] = None) -> dict:
    """Everything the dashboard's numbers need, for the last `days` local days (and the period before)."""
    now = now or utcnow_naive()
    start, prev_start, dates, tz = _bounds(days, tz_minutes, now)
    with session_scope() as s:
        business = s.get(Business, business_id)
        currency = business.currency if business else "USD"
        turns = (s.query(ChatTurn.created_at, ChatTurn.outcome, ChatTurn.desk, ChatTurn.thread_id,
                         ChatTurn.customer_id, ChatTurn.duration_ms)
                 .filter(ChatTurn.business_id == business_id, ChatTurn.created_at >= prev_start).all())
        ratings = Counter(r for (r,) in s.query(ReplyFeedback.rating).join(ChatTurn, ChatTurn.id == ReplyFeedback.turn_id)
                          .filter(ChatTurn.business_id == business_id, ChatTurn.created_at >= start))
        refunds = (s.query(PendingAction.status, PendingAction.amount)
                   .filter(PendingAction.business_id == business_id, PendingAction.kind == "refund",
                           PendingAction.created_at >= start).all())
        safety = Counter(k for (k,) in s.query(GuardrailEvent.kind)
                         .filter(GuardrailEvent.business_id == business_id, GuardrailEvent.created_at >= start))
        open_turns = _review_query(s, business_id, "unanswered", start).count()
        open_ratings = _review_query(s, business_id, "not_helpful", start).count()
        weekly = {"on": bool(business.weekly_email) if business else False,
                  "last_sent": _iso(business.weekly_email_at) if business else None}

    now_rows = [t for t in turns if t.created_at >= start]
    before = [t for t in turns if t.created_at < start]
    per_day = {d: Counter() for d in dates}
    for t in now_rows:
        d = (t.created_at + tz).date()
        if d in per_day:
            per_day[d][t.outcome] += 1
    questions_now = [t for t in now_rows if t.outcome in QUESTION_OUTCOMES]
    durations = sorted(t.duration_ms for t in questions_now if t.duration_ms)
    approved = [a for st, a in refunds if st in ("processing", "completed")]
    desks = Counter(t.desk for t in questions_now)
    from app.business import words
    return {
        "days": days, "from": dates[0].isoformat(), "to": dates[-1].isoformat(),
        **_counts(now_rows),
        "previous": _counts(before),
        "chats": len({t.thread_id for t in now_rows if t.thread_id}),
        "customers": len({t.customer_id for t in now_rows if t.customer_id and not t.customer_id.startswith("GST-")}),
        "guests": len({t.customer_id for t in now_rows if t.customer_id and t.customer_id.startswith("GST-")}),
        "typical_reply_seconds": round(durations[len(durations) // 2] / 1000, 1) if durations else None,
        "ratings": {"helpful": ratings[1], "not_helpful": ratings[-1]},
        "per_day": [{"date": d.isoformat(), "answered": c["answered"] + c["action"], "no_answer": c["no_answer"],
                     "handoff": c["handoff"]} for d, c in per_day.items()],
        "desks": {d: desks[d] for d in DESKS},
        "refunds": {"asked": sum(1 for st, _ in refunds if st not in ("awaiting_customer", "cancelled", "expired")),
                    "approved": len(approved), "approved_amount": format_money(sum(a or 0 for a in approved), currency),
                    "declined": sum(1 for st, _ in refunds if st == "rejected"),
                    "waiting": sum(1 for st, _ in refunds if st == "awaiting_staff")},
        "safety": {"stopped": sum(safety[k] for k in STOPPED), "hidden_numbers": sum(safety[k] for k in HIDDEN),
                   "replies_corrected": sum(safety[k] for k in CORRECTED)},
        "to_review": {"unanswered": open_turns, "not_helpful": open_ratings},
        "missed_searches": words.open_count(business_id),
        "weekly_email": weekly,
    }


def open_review_count(business_id: str, days: int = 90) -> int:
    """Replies waiting for the owner to look at (the menu's badge)."""
    start = utcnow_naive() - timedelta(days=days)
    with session_scope() as s:       # a reply can be both: count it once
        ids = {i for (i,) in _review_query(s, business_id, "unanswered", start).with_entities(ChatTurn.id)}
        ids |= {i for (i,) in _review_query(s, business_id, "not_helpful", start).with_entities(ChatTurn.id)}
        return len(ids)


# ---------- replies to look at ----------

def _review_query(s, business_id: str, kind: str, start: datetime):
    q = s.query(ChatTurn).filter(ChatTurn.business_id == business_id, ChatTurn.created_at >= start,
                                 ChatTurn.reviewed_at.is_(None))
    if kind == "unanswered":
        return q.filter(ChatTurn.outcome == "no_answer")
    if kind == "not_helpful":
        return q.join(ReplyFeedback, ReplyFeedback.turn_id == ChatTurn.id).filter(ReplyFeedback.rating == -1)
    raise ValueError(kind)


def _iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.isoformat() + "Z" if dt else None


def to_review(business_id: str, kind: str, days: int = 90) -> List[dict]:
    """Couldn't-answer replies or thumbs-down replies the owner hasn't marked as looked at, newest first."""
    start = utcnow_naive() - timedelta(days=days)
    with session_scope() as s:
        rows = _review_query(s, business_id, kind, start).order_by(ChatTurn.created_at.desc()).limit(LIST_SIZE).all()
        comments = {f.turn_id: f.comment for f in
                    s.query(ReplyFeedback).filter(ReplyFeedback.turn_id.in_([r.id for r in rows] or [-1]))}
        return [{"turn_id": r.id, "question": r.question or "", "reply": r.reply or "", "desk": r.desk,
                 "created_at": _iso(r.created_at), "comment": comments.get(r.id),
                 "can_open": bool(r.thread_id)} for r in rows]


def mark_reviewed(business_id: str, turn_id: int) -> None:
    with session_scope() as s:
        turn = s.get(ChatTurn, turn_id)
        if turn is None or turn.business_id != business_id:
            raise NotFound("That reply isn't on your dashboard.")
        turn.reviewed_at = utcnow_naive()


def turn_thread(business_id: str, turn_id: int):
    """(thread_id, message_id) of one of the business's replies, to open its chat."""
    with session_scope() as s:
        turn = s.get(ChatTurn, turn_id)
        if turn is None or turn.business_id != business_id or not turn.thread_id:
            raise NotFound("That chat isn't available any more.")
        return turn.thread_id, turn.message_id


def set_weekly_email(business_id: str, on: bool) -> None:
    with session_scope() as s:
        s.get(Business, business_id).weekly_email = on


# ---------- the weekly email ----------

def _pct(x: Optional[float]) -> str:
    return f"{round(x * 100)}%" if x is not None else "-"


def weekly_email(business_id: str, to: str, name: str, base_url: str, now: Optional[datetime] = None) -> Email:
    """The summary of the last 7 days for one owner."""
    data = summary(business_id, 7, now=now)
    with session_scope() as s:
        business = s.get(Business, business_id)
        company = business.name
    unanswered = to_review(business_id, "unanswered", days=7)[:5]
    first = (name or "").split(" ")[0] or "there"
    lines = [
        f"Hi {first},",
        f"Here's how your support assistant did in the last 7 days ({data['from']} to {data['to']}).",
        "\n".join([
            f"Questions from customers: {data['questions']}",
            f"Answered by the assistant: {data['answered']} ({_pct(data['answered_share'])})",
            f"Couldn't answer: {data['no_answer']}",
            f"Handed to your team: {data['handoff']}",
            f"Customer ratings: {data['ratings']['helpful']} helpful, {data['ratings']['not_helpful']} not helpful",
            f"Refunds approved: {data['refunds']['approved']} ({data['refunds']['approved_amount']}). "
            f"Waiting for your team: {data['refunds']['waiting']}",
        ]),
    ]
    if unanswered:
        lines.append("Questions it couldn't answer:\n" + "\n".join(f'- "{u["question"][:120]}"' for u in unanswered))
    if data["missed_searches"]:
        lines.append(f"{data['missed_searches']} customer search(es) found nothing in your documents. "
                     "Add the missing words under Customer words.")
    url = f"{base_url}/setup#dashboard"
    lines += ["See everything on your dashboard:", url,
              "You get this email once a week. You can turn it off on the dashboard."]
    subject = (f"{company} this week: {data['questions']} questions, {_pct(data['answered_share'])} answered"
               if data["questions"] else f"{company} this week: no questions yet")
    return Email(to=to, subject=subject, text="\n\n".join(lines) + "\n", kind="weekly_summary",
                 business_id=business_id, sender_name=company, action_url=url, action_label="Open your dashboard")


def owners_of(business_id: str) -> List[tuple]:
    """(email, name) of the business's active owners who can receive email."""
    with session_scope() as s:
        rows = (s.query(Customer.email, Customer.name)
                .filter(Customer.business_id == business_id, Customer.role == "owner",
                        Customer.disabled_at.is_(None), Customer.password_hash.isnot(None)).all())
    return [(e, n) for e, n in rows if can_receive(e)]


def send_weekly_reports(base_url: str, now: Optional[datetime] = None) -> int:
    """Run daily. Each business with the weekly email on gets it once 7 days have passed since the last one.
    The first run only starts the clock, so upgrading or starting the app never sends a burst of emails.
    Weeks without a single question send nothing. Returns how many emails went out."""
    from app.email.service import send
    now = now or utcnow_naive()
    with session_scope() as s:
        due = []
        for b in s.query(Business).filter(Business.weekly_email.is_(True), Business.verified_at.isnot(None)):
            if b.weekly_email_at is None:
                b.weekly_email_at = now
            elif now - b.weekly_email_at >= timedelta(days=7):
                due.append(b.id)
    sent = 0
    for business_id in due:
        if summary(business_id, 7, now=now)["questions"]:
            for email, name in owners_of(business_id):
                send(weekly_email(business_id, email, name, base_url, now=now))
                sent += 1
        with session_scope() as s:
            s.get(Business, business_id).weekly_email_at = now
    if sent:
        logger.info("Sent %d weekly summary email(s)", sent)
    return sent


# ---------- privacy ----------

def forget_customer(s, customer_id: str) -> None:
    """Account deleted: keep the counts, drop the words and the link to the person (inside their session)."""
    s.query(ChatTurn).filter(ChatTurn.customer_id == customer_id).update(
        {ChatTurn.customer_id: None, ChatTurn.thread_id: None, ChatTurn.message_id: None,
         ChatTurn.question: None, ChatTurn.reply: None}, synchronize_session=False)
    s.query(ReplyFeedback).filter(ReplyFeedback.customer_id == customer_id).update(
        {ReplyFeedback.customer_id: None, ReplyFeedback.comment: None}, synchronize_session=False)


def export_customer(s, customer_id: str) -> List[dict]:
    """The customer's ratings, for "download my data"."""
    rows = (s.query(ReplyFeedback, ChatTurn).join(ChatTurn, ChatTurn.id == ReplyFeedback.turn_id)
            .filter(ReplyFeedback.customer_id == customer_id).order_by(ReplyFeedback.created_at).all())
    return [{"reply": t.reply, "rating": "helpful" if f.rating == 1 else "not helpful", "comment": f.comment,
             "at": _iso(f.updated_at)} for f, t in rows]


def delete_old(s, cutoff: datetime) -> int:
    """Daily clean-up: turns (and their ratings) older than the chat retention period."""
    old = [i for (i,) in s.query(ChatTurn.id).filter(ChatTurn.created_at < cutoff)]
    for chunk in (old[i:i + 500] for i in range(0, len(old), 500)):
        s.query(ReplyFeedback).filter(ReplyFeedback.turn_id.in_(chunk)).delete(synchronize_session=False)
        s.query(ChatTurn).filter(ChatTurn.id.in_(chunk)).delete(synchronize_session=False)
    return len(old)
