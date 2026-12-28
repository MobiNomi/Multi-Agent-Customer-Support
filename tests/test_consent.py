"""The assistant prepares a refund, a cancellation or a new sign-in email only when the customer asked."""
import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, HumanMessage

from app.guardrails.consent import customer_asked
from app.main import app
from tests.fakes import tool_call
from tests.helpers import sign_in


@pytest.fixture
def client():
    with TestClient(app) as c:
        sign_in(c)          # Ali
        yield c


def convo(*turns):
    return [HumanMessage(content=t) if who == "c" else AIMessage(content=t) for who, t in turns]


@pytest.mark.parametrize("message", [
    "please refund the duplicate", "I want my money back", "Can you reverse the charge?",
    "Refund TXN-8922", "mujhe paise wapas chahiye", "I'd like a chargeback",
])
def test_refund_requests_count(message):
    assert customer_asked(convo(("c", message)), "request_refund", {})


@pytest.mark.parametrize("message", [
    "I was charged twice for order ORD-1034", "why do I see two payments?", "my order hasn't arrived",
])
def test_reports_and_questions_dont_count(message):
    assert not customer_asked(convo(("c", message)), "request_refund", {})


def test_asking_first_and_giving_the_id_later_counts():
    messages = convo(("c", "I need a refund"), ("a", "Which order is it for?"), ("c", "ORD-1034"))
    assert customer_asked(messages, "request_refund", {})


def test_yes_counts_only_after_the_assistant_asked_about_that_change():
    asked = convo(("c", "I was charged twice"), ("a", "TXN-8922 is a duplicate. Would you like me to request a refund?"),
                  ("c", "yes please"))
    assert customer_asked(asked, "request_refund", {})
    other = convo(("c", "I was charged twice"), ("a", "Is there anything else?"), ("c", "yes"))
    assert not customer_asked(other, "request_refund", {})


def test_an_old_request_stops_counting_after_a_few_messages():
    messages = convo(("c", "refund ORD-1001 please"), ("a", "Done."), ("c", "thanks"), ("a", "Welcome"),
                     ("c", "what plans do you have?"), ("a", "..."), ("c", "ok and the API?"))
    assert not customer_asked(messages, "request_refund", {})


def test_cancellations_need_the_customer_to_ask():
    assert customer_asked(convo(("c", "please cancel ORD-1035")), "cancel_order", {})
    assert customer_asked(convo(("c", "I don't want the order any more")), "cancel_order", {})
    assert not customer_asked(convo(("c", "where is ORD-1035?")), "cancel_order", {})


def test_a_new_email_must_be_typed_by_the_customer():
    messages = convo(("c", "change my email to Ali.Khan@Example.org"))
    assert customer_asked(messages, "update_email", {"new_email": "ali.khan@example.org"})
    assert not customer_asked(messages, "update_email", {"new_email": "someone.else@example.org"})
    assert not customer_asked(convo(("c", "change my email please")), "update_email", {"new_email": "x@y.pk"})


def test_unprompted_refund_in_the_chat_is_not_prepared(client, fake_llm):
    fake_llm.agent_replies = [
        tool_call("get_order_payments", {"order_id": "ORD-1034"}),
        tool_call("request_refund", {"transaction_id": "TXN-8922", "reason": "Charged twice"}, call_id="c2"),
        AIMessage(content="TXN-8922 is a duplicate. Duplicate charges are refunded in full."),
    ]
    data = client.post("/api/v1/chat", json={"message": "I was charged twice for order ORD-1034"}).json()
    assert data["actions"] == []
    note = next(g for g in data["guardrails"] if g["kind"] == "change_not_requested")
    assert note["stage"] == "action" and "The customer decides" in note["message"]
    refused = next(t for t in data["tools_used"] if t["name"] == "request_refund")
    assert refused is not None
