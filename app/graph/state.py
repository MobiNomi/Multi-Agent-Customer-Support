from typing import Annotated, List, Optional, TypedDict

from langchain_core.messages import AnyMessage
from langgraph.graph.message import add_messages


class SupportState(TypedDict, total=False):
    # Full conversation for this session; add_messages appends instead of overwriting.
    messages: Annotated[List[AnyMessage], add_messages]
    customer_id: str
    business_id: str          # the business the customer belongs to; decides prompts and documents
    guest: bool               # a visitor without an account: documents only (app/auth/visitors.py)
    needs_verification: bool  # this turn, a guest asked for something only a signed-in customer can get
    # Set by the supervisor each turn.
    intent: Optional[str]
    assigned_agent: Optional[str]
    confidence: float
    needs_human: bool
    # Set when a ticket is opened during the current turn.
    ticket_id: Optional[str]
    resolution: Optional[str]
    # Guardrails that fired during the current turn (reset by the API each turn).
    guardrail_notes: List[dict]
