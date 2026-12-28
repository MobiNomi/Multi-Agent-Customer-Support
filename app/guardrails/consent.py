"""The assistant prepares an account change only when the customer asked for it.

"I was charged twice" is a report, not a request: the assistant checks the payments and explains what it
found and what the policy says, and the customer decides. A refund request is prepared only when the
customer asks for one ("please refund it", "I want my money back", or "yes" when the assistant asked
whether they want one). The same goes for cancelling an order, and a new sign-in email must be an address
the customer typed themselves.

This is checked in code, in the tool executor, so it holds whatever the model decides.
"""
import re
from typing import List, Optional

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage

from app.textnorm import normalize_text

# How many of the customer's latest messages count: they may ask first and give the order number after.
RECENT_MESSAGES = 3

ASKS = {
    "request_refund": re.compile(
        r"\b(refund\w*|money back|reimburs\w*|charge ?back|reverse (the|my|this|that) (charge|payment)|"
        r"return (my|the) (money|payment)|pay me back|paise? wap[ai]s|paisay wap[ai]s|wap[ai]s (kar|kr))", re.I),
    "cancel_order": re.compile(
        r"\b(cancel\w*|don'?t want (it|the order|this order|my order)|stop (the|my|this) order|"
        r"order (band|khatam) (kar|kr))", re.I),
}
TOPIC = {"request_refund": re.compile(r"refund", re.I), "cancel_order": re.compile(r"cancel", re.I),
         "update_email": re.compile(r"e-?mail", re.I)}
YES = re.compile(r"^\W*(yes|yeah|yep|yup|sure|ok(ay)?|please|go ahead|do it|do that|haan?|ji|jee|"
                 r"th(ee|i)k hai)\b", re.I)

NOT_ASKED = {
    "request_refund": "Not prepared: the customer hasn't asked for a refund. Tell them what you found and what "
                      "the policy says, and let them decide. Prepare a refund only if they ask for one.",
    "cancel_order": "Not prepared: the customer hasn't asked to cancel this order. Answer their question, and "
                    "prepare a cancellation only if they ask for one.",
    "update_email": "Not prepared: the customer hasn't typed this new email address themselves. Ask them to "
                    "write the exact address they want to sign in with.",
}


def _text(message: BaseMessage) -> str:
    content = message.content if isinstance(message.content, str) else str(message.content)
    return normalize_text(content)


def _recent_customer_messages(messages: List[BaseMessage]) -> List[str]:
    return [_text(m) for m in messages if isinstance(m, HumanMessage)][-RECENT_MESSAGES:]


def _last_reply_before_latest_question(messages: List[BaseMessage]) -> Optional[str]:
    """The assistant's last written reply before the customer's latest message."""
    latest = max((i for i, m in enumerate(messages) if isinstance(m, HumanMessage)), default=None)
    if latest is None:
        return None
    for m in reversed(messages[:latest]):
        if isinstance(m, AIMessage) and m.content and not getattr(m, "tool_calls", None):
            return _text(m)
    return None


def customer_asked(messages: List[BaseMessage], tool_name: str, args: dict) -> bool:
    """Whether the customer asked for the change this tool would prepare."""
    recent = _recent_customer_messages(messages)
    if not recent:
        return False
    if tool_name == "update_email":
        address = str(args.get("new_email") or "").strip().lower()
        return bool(address) and any(address in text.lower() for text in recent)
    pattern = ASKS.get(tool_name)
    if pattern is None:
        return True
    if any(pattern.search(text) for text in recent):
        return True
    # "yes" to the assistant asking whether they want one.
    previous = _last_reply_before_latest_question(messages)
    return bool(YES.search(recent[-1]) and previous and TOPIC[tool_name].search(previous))
