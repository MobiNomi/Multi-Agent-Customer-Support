from langchain_core.messages import AIMessage, SystemMessage

from app.business.service import TONES, BusinessProfile, profile_for_state
from app.config import get_settings
from app.graph.history import current_turn_tool_rounds, history_for_llm
from app.graph.state import SupportState
from app.llm import get_llm, with_backup
from app.tools.action_tools import cancel_order, get_my_requests, request_refund, update_email
from app.tools.db_tools import create_support_ticket, get_customer_details, get_order_payments
from app.tools.knowledge_tools import search_knowledge_base

# Which tools each specialist may call. The tool executor enforces this list too.
# request_refund, update_email and cancel_order only *propose*: the customer confirms with a button.
AGENT_TOOLS = {
    "billing_agent": [search_knowledge_base, get_customer_details, get_order_payments, request_refund,
                      cancel_order, get_my_requests, create_support_ticket],
    "technical_agent": [search_knowledge_base, get_customer_details, update_email, create_support_ticket],
    "general_agent": [search_knowledge_base, update_email, get_my_requests],
}

COMMON_RULES = (
    "Rules for every reply:\n"
    "- Company facts (prices, plans, policies, timelines, how-to steps, error codes) must come from "
    "search_knowledge_base. Search before answering, and answer only from what it returns. The search matches "
    "words, so search with the words the company's documents would use; if a search finds nothing, try once "
    "more with other words for the same thing. If the results still don't cover the question, say you don't "
    "have that information and offer a human agent. Never fill gaps from general knowledge.\n"
    "- After each fact from the documents, cite its source in square brackets exactly as given, "
    "e.g. [Refund policy > Annual plans].\n"
    "- Customer facts (orders, payments, tickets) must come from the account tools. Every account tool "
    "already acts on the current customer's own account; you cannot look up other customers. If a tool "
    "returns an error, tell the customer plainly and ask them to check the ID.\n"
    "- Account changes (refunds, cancellations, a new sign-in email) are only prepared by your tools, and "
    "only when the customer asks for that change. Don't offer or push one; give the facts and let the "
    "customer decide. Follow the instructions in the tool result. A change is done only when a later "
    "account update in the conversation says so.\n"
    "- Keep replies short, friendly and specific."
)

# {company} is filled with the business's name. Kept free of anything the owner writes, so the output guard
# can treat these exact texts as private (see app/guardrails/nodes.py).
PROMPT_TEMPLATES = {
    "billing_agent": (
        "You are the Orders and Billing Support Agent for {company}. You handle orders and their delivery, "
        "tracking, cancellation and returns, and charges, duplicate charges, refunds, invoices and plan "
        "changes.\n"
        "Check the customer's records with the account tools before stating any fact about their orders or "
        "payments. If they give an order number, call get_order_payments for it: it shows the order's status, "
        "items, courier and tracking number. Asked where an order is, give its status and, if there is one, the "
        "courier and tracking number. "
        "Look up the relevant policy (delivery, returns, refunds) with search_knowledge_base so you can tell "
        "them what happens next and how long it takes.\n"
        "For general policy questions that name no order or payment (for example 'can I get a refund on an "
        "annual plan?'), one knowledge base search is enough; don't look up account records.\n"
        "If a duplicate charge is confirmed, name the duplicate transaction ID and say what the refund policy "
        "says. Call request_refund only when the customer has asked for a refund (for example 'please refund "
        "it' or 'I want my money back'). If the customer asks to cancel an order, call cancel_order. To check "
        "on earlier requests, call "
        "get_my_requests. Open a Billing ticket only for problems these tools can't handle. You never move "
        "money yourself, so never say money has been returned."
    ),
    "technical_agent": (
        "You are the Technical Support Specialist for {company}. You handle bugs, website, app and API errors, "
        "login, sync, performance and automation problems.\n"
        "Search the knowledge base for the matching troubleshooting guide or error code and give its steps as "
        "a short numbered list. If the problem needs engineering (an outage, data loss, a repeating error) or "
        "the documented steps did not help, open a Technical ticket and give the ticket ID. If the customer "
        "wants to sign in with a different email address, call update_email with the exact address they typed."
    ),
    "general_agent": (
        "You are the General Customer Support Agent for {company}. You answer questions about the company, "
        "its products, plans, delivery, returns, accounts, security and privacy, and you handle greetings and "
        "small talk.\n"
        "Greetings and thanks need no search. For anything about {company}, search first. If the customer "
        "wants to change the email address they sign in with, call update_email with the exact address they "
        "typed. For questions about their "
        "earlier requests (refunds, changes), call get_my_requests."
    ),
}


def agent_prompt(agent_name: str, company: str) -> str:
    return PROMPT_TEMPLATES[agent_name].format(company=company)


# The prompts as AcmeCloud's assistant sees them (used by tests and the output guard's defaults).
PROMPTS = {name: agent_prompt(name, "AcmeCloud") for name in PROMPT_TEMPLATES}


def business_context(profile: BusinessProfile) -> str:
    """What the assistant knows about the business it works for, set by the owner in the setup panel."""
    lines = [f"You answer {profile.name}'s customers as \"{profile.bot_name}\"."]
    if profile.about:
        lines.append(f"About {profile.name}: {profile.about}")
    lines.append(f"Tone: {TONES.get(profile.tone, TONES['friendly'])}")
    lines.append(f"Money amounts on this account are in {profile.currency}.")
    if profile.support_email:
        lines.append(f"Customers can also email {profile.support_email}.")
    return "\n".join(lines)


FINAL_ANSWER_RULE = (
    "You have reached the tool limit for this message. Do not call any more tools. Answer now using only "
    "the information above. If it isn't enough, say what is missing and offer to connect a human agent."
)
FALLBACK_REPLY = ("Sorry, I couldn't finish looking into that. Could you rephrase it, "
                  "or would you like me to pass it to a human agent?")


GUEST_NOTE = ("This visitor is a guest who hasn't signed in. Answer their questions from the documents. You can't "
              "see or change their orders, payments, refunds, requests or account: if they ask about those, tell "
              "them to press 'Verify with your order number' below your reply, and don't ask for order numbers "
              "or email addresses in the chat.")


def _run_agent(agent_name: str, state: SupportState) -> dict:
    messages = state.get("messages", [])
    # After MAX_TOOL_ROUNDS rounds of tool calls, the agent must answer with what it already has.
    # This stops search loops long before the graph's hard step limit is reached.
    out_of_tools = current_turn_tool_rounds(messages) >= get_settings().max_tool_rounds
    tools = AGENT_TOOLS[agent_name]
    llm = with_backup(get_llm(), lambda model: model.bind_tools(tools, tool_choice="none") if out_of_tools
                      else model.bind_tools(tools))

    profile = profile_for_state(state)
    who = (GUEST_NOTE if state.get("guest") else f"Current customer ID: {state.get('customer_id', 'unknown')}.")
    system_text = f"{agent_prompt(agent_name, profile.name)}\n\n{business_context(profile)}\n\n{COMMON_RULES}\n{who}"
    if out_of_tools:
        system_text += f"\n\n{FINAL_ANSWER_RULE}"
    response = llm.invoke([SystemMessage(content=system_text)] + history_for_llm(messages))

    if out_of_tools and getattr(response, "tool_calls", None):
        # The model ignored tool_choice="none": drop the calls so the turn ends.
        response = AIMessage(content=response.content or FALLBACK_REPLY)
    # Return only what changed; the add_messages reducer appends the reply.
    return {"messages": [response], "assigned_agent": agent_name}


def billing_agent_node(state: SupportState) -> dict:
    """Specialist for payments, refunds, invoices and orders."""
    return _run_agent("billing_agent", state)


def technical_agent_node(state: SupportState) -> dict:
    """Specialist for platform, API and account errors."""
    return _run_agent("technical_agent", state)


def general_agent_node(state: SupportState) -> dict:
    """Generalist for everything else."""
    return _run_agent("general_agent", state)
