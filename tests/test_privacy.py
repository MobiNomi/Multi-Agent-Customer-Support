"""Customers' data: download it, delete the account, and old chats deleted automatically."""
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

from app import privacy
from app.database.connection import session_scope
from app.database.models import (AccountLink, Conversation, ConversationUpdate, Customer, Order, PendingAction,
                                 SupportTicket, utcnow_naive)
from app.main import app
from tests.fakes import tool_call
from tests.helpers import ALI, DEMO_PASSWORD, SARA, sign_in, switch_to


@pytest.fixture
def client(fake_llm):
    with TestClient(app) as c:
        sign_in(c)                       # Ali, CUS-1001
        yield c


def chat(client, fake_llm, message, replies=None, session_id=None):
    fake_llm.agent_replies = replies or [AIMessage(content="Happy to help.")]
    body = {"message": message, **({"session_id": session_id} if session_id else {})}
    res = client.post("/api/v1/chat", json=body)
    assert res.status_code == 200, res.text
    return res.json()


def saved_messages(client, thread_id):
    state = client.app.state.graph.get_state({"configurable": {"thread_id": thread_id}})
    return state.values.get("messages", []) if state and state.values else []


# ---------- chats are remembered so they can be found again ----------

def test_every_chat_is_recorded_with_its_last_message_time(client, fake_llm):
    data = chat(client, fake_llm, "hello")
    thread_id = f"CUS-1001:{data['session_id']}"
    with session_scope() as s:
        row = s.get(Conversation, thread_id)
        assert row.customer_id == "CUS-1001" and row.business_id == "BIZ-1001"
        first = row.last_message_at
    chat(client, fake_llm, "and again", session_id=data["session_id"])
    with session_scope() as s:
        assert s.get(Conversation, thread_id).last_message_at >= first
        assert s.query(Conversation).count() == 1


def test_chats_from_before_the_table_existed_are_found(client, fake_llm):
    data = chat(client, fake_llm, "hello")
    with session_scope() as s:
        s.query(Conversation).delete()
    assert privacy.backfill(client.app.state.graph.checkpointer) == 1
    with session_scope() as s:
        assert s.get(Conversation, f"CUS-1001:{data['session_id']}").customer_id == "CUS-1001"
    assert privacy.backfill(client.app.state.graph.checkpointer) == 0          # only once


# ---------- download my data ----------

def test_customers_download_everything_kept_about_them(client, fake_llm):
    chat(client, fake_llm, "I was charged twice for ORD-1034, please refund it", replies=[
        tool_call("request_refund", {"transaction_id": "TXN-8922", "reason": "Charged twice"}),
        AIMessage(content="I've prepared the refund request. Press Confirm below."),
    ])
    res = client.get("/api/v1/auth/my-data")
    assert res.status_code == 200
    assert res.headers["content-disposition"].startswith('attachment; filename="my-data-acmecloud-')
    data = res.json()
    assert data["account"]["email"] == ALI and data["business"]["name"] == "AcmeCloud"
    order = next(o for o in data["orders"] if o["order_id"] == "ORD-1034")
    assert {p["transaction_id"] for p in order["payments"]} == {"TXN-8921", "TXN-8922"}
    assert data["requests"][0]["kind"] == "refund"
    messages = data["chats"][0]["messages"]
    assert messages[0] == {"role": "customer", "content": "I was charged twice for ORD-1034, please refund it"}
    assert messages[-1]["role"] == "assistant"
    assert "password" not in str(data["account"]).lower()             # never the password hash


def test_a_download_has_only_the_signed_in_customers_data(client, fake_llm):
    chat(client, fake_llm, "hello from Ali")
    switch_to(client, SARA)
    data = client.get("/api/v1/auth/my-data").json()
    assert data["account"]["email"] == SARA and data["chats"] == []
    assert all(o["order_id"] != "ORD-1034" for o in data["orders"])
    client.post("/api/v1/auth/logout")
    assert client.get("/api/v1/auth/my-data").status_code == 401


# ---------- delete my account ----------

def test_deleting_an_account_needs_the_password(client, fake_llm):
    res = client.post("/api/v1/auth/delete-account", json={"password": "wrong-password"})
    assert res.status_code == 400 and "isn't right" in res.json()["detail"]
    assert client.get("/api/v1/auth/me").status_code == 200                  # nothing happened


def test_deleting_an_account_removes_personal_data_and_keeps_order_records(client, fake_llm):
    data = chat(client, fake_llm, "my API keeps failing", replies=[
        tool_call("create_support_ticket", {"category": "Technical", "description": "API errors for Ali"}),
        AIMessage(content="I've opened ticket for you."),
    ])
    thread_id = f"CUS-1001:{data['session_id']}"
    chat(client, fake_llm, "please change my email to ali.new@example.org", session_id=data["session_id"],
         replies=[tool_call("update_email", {"new_email": "ali.new@example.org"}), AIMessage(content="Confirm below.")])
    assert saved_messages(client, thread_id)

    res = client.post("/api/v1/auth/delete-account", json={"password": DEMO_PASSWORD})
    assert res.status_code == 200 and res.json()["redirect"] == "/b/acmecloud"
    assert "has been deleted" in res.json()["detail"]
    assert client.get("/api/v1/auth/me").status_code == 401                  # signed out

    assert saved_messages(client, thread_id) == []                           # the chat is gone
    with session_scope() as s:
        ali = s.get(Customer, "CUS-1001")
        assert ali.name == "Deleted customer" and ali.email.endswith("@deleted.invalid")
        assert ali.password_hash is None and ali.disabled_at is not None
        assert s.query(SupportTicket).filter_by(customer_id="CUS-1001").count() == 0
        assert s.query(PendingAction).filter_by(customer_id="CUS-1001", kind="update_email").count() == 0
        assert s.query(Conversation).filter_by(customer_id="CUS-1001").count() == 0
        assert s.query(ConversationUpdate).filter_by(customer_id="CUS-1001").count() == 0
        assert s.query(Order).filter_by(customer_id="CUS-1001").count() > 0       # the shop's records stay
        assert s.get(Customer, "CUS-1002").email == SARA                          # nobody else is touched

    assert client.post("/api/v1/auth/login", json={"email": ALI, "password": DEMO_PASSWORD}).status_code == 401
    again = client.post("/api/v1/auth/register", json={"name": "Ali Khan", "email": ALI,
                                                       "password": "a-fresh-start-77"})
    assert again.status_code == 201                                          # the email is free again


def test_staff_cant_use_the_customer_delete(client):
    client.post("/api/v1/auth/logout")
    client.post("/api/v1/staff/login", json={"email": "staff@acmecloud.example", "password": DEMO_PASSWORD})
    assert client.post("/api/v1/auth/delete-account", json={"password": DEMO_PASSWORD}).status_code == 401
    with pytest.raises(LookupError):
        privacy.delete_customer("STF-1001", client.app.state.graph.checkpointer)


# ---------- old chats deleted automatically ----------

def _age(thread_id, days):
    with session_scope() as s:
        s.get(Conversation, thread_id).last_message_at = utcnow_naive() - timedelta(days=days)


def test_chats_older_than_the_retention_period_are_deleted(client, fake_llm):
    old = chat(client, fake_llm, "an old question")["session_id"]
    new = chat(client, fake_llm, "a new question")["session_id"]
    old_id, new_id = f"CUS-1001:{old}", f"CUS-1001:{new}"
    _age(old_id, 200)
    counts = privacy.cleanup(client.app.state.graph.checkpointer, days=180)
    assert counts["chats"] == 1
    assert saved_messages(client, old_id) == [] and saved_messages(client, new_id)
    with session_scope() as s:
        assert s.get(Conversation, old_id) is None and s.get(Conversation, new_id) is not None
    assert client.get(f"/api/v1/sessions/{old}/messages").json()["messages"] == []


def test_zero_days_keeps_chats_forever(client, fake_llm):
    session = chat(client, fake_llm, "keep me")["session_id"]
    _age(f"CUS-1001:{session}", 5000)
    assert privacy.cleanup(client.app.state.graph.checkpointer, days=0)["chats"] == 0
    assert saved_messages(client, f"CUS-1001:{session}")


def test_the_clean_up_runs_when_the_app_starts(fake_llm, monkeypatch):
    from app import config
    monkeypatch.setenv("CHAT_RETENTION_DAYS", "30")
    config.get_settings.cache_clear()
    with TestClient(app) as c:
        sign_in(c)
        session = chat(c, fake_llm, "hello")["session_id"]
    _age(f"CUS-1001:{session}", 31)
    with TestClient(app) as c:                                               # a restart
        with session_scope() as s:
            assert s.get(Conversation, f"CUS-1001:{session}") is None
        assert c.get("/api/v1/auth/options").json()["chat_retention_days"] == 30


def test_long_dead_email_links_are_cleared(client):
    client.post("/api/v1/account/forgot-password", json={"email": ALI})
    with session_scope() as s:
        s.query(AccountLink).one().expires_at = utcnow_naive() - timedelta(days=40)
    assert privacy.cleanup(client.app.state.graph.checkpointer)["dead_links"] == 1


def test_owner_scripts_export_delete_and_clean_up(client, fake_llm, capsys):
    import json
    import sys
    from unittest.mock import patch
    from scripts import cleanup, customer_data
    FATIMA = "fatima@example.com"
    with patch.object(sys, "argv", ["customer_data", "export", FATIMA, "--business", "neel-threads"]):
        assert customer_data.main() == 0
    assert json.loads(capsys.readouterr().out)["account"]["email"] == FATIMA
    with patch.object(sys, "argv", ["customer_data", "delete", FATIMA, "--business", "neel-threads", "--yes"]):
        assert customer_data.main() == 0
    out = capsys.readouterr().out
    assert out.startswith(f"Deleted {FATIMA}'s account at Neel Threads") and "without their name or email" in out
    with patch.object(sys, "argv", ["customer_data", "export", FATIMA, "--business", "neel-threads"]):
        assert customer_data.main() == 1                                 # gone
    with patch.object(sys, "argv", ["customer_data", "export", "nobody@x.pk", "--business", "acmecloud"]):
        assert customer_data.main() == 1
    with patch.object(sys, "argv", ["cleanup", "--days", "90"]):
        assert cleanup.main() == 0
    assert "kept 90 days" in capsys.readouterr().out
