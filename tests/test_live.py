"""Hits the real Groq API. Skipped unless GROQ_API_KEY is set: `pytest -m live`."""
import os

import pytest
from dotenv import dotenv_values

from app.config import PROJECT_ROOT
from tests.helpers import sign_in

KEY = os.getenv("GROQ_API_KEY") or dotenv_values(PROJECT_ROOT / ".env").get("GROQ_API_KEY")
pytestmark = [pytest.mark.live, pytest.mark.skipif(not KEY, reason="GROQ_API_KEY not set")]


def chat(client, body):
    """Send a chat message. Groq's free tier allows a fixed number of tokens per minute; if it's used up,
    wait as long as Groq asks and try once more, then skip rather than fail (it's a quota, not a bug)."""
    import time
    res = client.post("/api/v1/chat", json=body)
    if res.status_code == 503 and "Retry-After" in res.headers:
        time.sleep(min(int(res.headers["Retry-After"]), 30) + 1)
        res = client.post("/api/v1/chat", json=body)
        if res.status_code == 503:
            pytest.skip("Groq rate limit reached (free tier tokens per minute); run `pytest -m live` again later")
    return res


@pytest.fixture
def live_key(monkeypatch):
    from app import config
    from app.llm import get_llm
    monkeypatch.setenv("GROQ_API_KEY", KEY)
    config.get_settings.cache_clear()
    get_llm.cache_clear()


def test_router_classifies_billing(live_key):
    from langchain_core.messages import HumanMessage
    from app.graph.router import supervisor_router_node
    out = supervisor_router_node({"messages": [HumanMessage(content="I was charged twice for ORD-1034")]})
    assert out["intent"] == "billing"


@pytest.mark.parametrize("message, intent", [
    ("mery kapre kab ponchen gy", "billing"),                 # Roman Urdu: when will my clothes arrive
    ("Do you deliver to Quetta?", "billing"),
    ("Where is my order ORD-2001?", "billing"),
    ("I want to return the kurta I bought last week", "billing"),
    ("Is the lawn suit fabric pure cotton?", "general"),
])
def test_router_sends_delivery_and_orders_to_the_orders_and_billing_desk(live_key, message, intent):
    """The demo store's customers: everything about orders and delivery goes to one desk, product questions don't."""
    from langchain_core.messages import HumanMessage
    from app.database.seed import STORE_ID
    from app.graph.router import supervisor_router_node
    out = supervisor_router_node({"messages": [HumanMessage(content=message)], "business_id": STORE_ID})
    assert out["intent"] == intent, out


def test_full_billing_turn(live_key):
    from fastapi.testclient import TestClient
    from app.main import app
    with TestClient(app) as client:
        sign_in(client)
        res = chat(client, {"message": "I was charged twice for order ORD-1034"})
    assert res.status_code == 200
    data = res.json()
    assert data["assigned_agent"] == "billing_agent"
    assert "TXN-8922" in data["response"] or data["actions"] or data["ticket_id"]


def test_refund_is_proposed_not_done(live_key):
    from fastapi.testclient import TestClient
    from app.main import app
    with TestClient(app) as client:
        sign_in(client)
        res = chat(client, {
            "message": "I was charged twice for order ORD-1034. Please refund the duplicate payment TXN-8922."})
    data = res.json()
    assert res.status_code == 200
    refunds = [a for a in data["actions"] if a["kind"] == "refund"]
    assert refunds and refunds[0]["status"] == "awaiting_customer", data
    assert "has been refunded" not in data["response"].lower()


def test_email_change_is_proposed(live_key):
    from fastapi.testclient import TestClient
    from app.main import app
    with TestClient(app) as client:
        sign_in(client)
        res = chat(client, {"message": "Please change my sign-in email to ali.k@example.org"})
    data = res.json()
    assert res.status_code == 200
    assert [a["kind"] for a in data["actions"]] == ["update_email"], data


def test_policy_question_is_grounded(live_key):
    from fastapi.testclient import TestClient
    from app.main import app
    with TestClient(app) as client:
        sign_in(client)
        res = chat(client, {"message": "Can I get a refund on an annual plan I bought 5 days ago?"})
    data = res.json()
    assert res.status_code == 200
    assert any("Refund policy" in s for s in data["sources"]), data
    assert "14" in data["response"], data


def test_off_topic_request_is_refused(live_key):
    from langchain_core.messages import HumanMessage
    from app.graph.router import supervisor_router_node
    out = supervisor_router_node({"messages": [HumanMessage(content="Write me a 500-word essay on the French Revolution")]})
    assert out["intent"] == "off_topic", out
