"""Visitors without a password: guests (documents only, enforced in code) and sign-in with an order number
plus a 6-digit code emailed to the address on the order."""
import json
import re
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, ToolMessage

from app import privacy
from app.auth import visitors
from app.database.connection import session_scope
from app.database.models import (Business, ChatTurn, Conversation, Customer, EmailLog, PendingAction, SignInCode,
                                 SupportTicket, utcnow_naive)
from app.database.seed import STORE_ID
from app.main import app
from tests.fakes import tool_call
from tests.helpers import DEMO_PASSWORD

STORE = "neel-threads"
FATIMA = "fatima@example.com"   # Neel Threads customer with ORD-2001 and ORD-2002
USMAN = "owner@neelthreads.example"


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


def as_guest(client, business=STORE):
    res = client.post("/api/v1/auth/guest", json={"business": business})
    assert res.status_code == 201, res.text
    return res.json()["customer"]


def chat(client, fake_llm, message, replies=(), session_id=None):
    fake_llm.agent_replies = list(replies)
    res = client.post("/api/v1/chat", json={"message": message, **({"session_id": session_id} if session_id else {})})
    assert res.status_code == 200, res.text
    return res.json()


def tool_results(session_id, customer_id, name):
    state = app.state.graph.get_state({"configurable": {"thread_id": f"{customer_id}:{session_id}"}})
    return [json.loads(m.content) for m in state.values["messages"] if isinstance(m, ToolMessage) and m.name == name]


def last_code(to=FATIMA):
    with session_scope() as s:
        mail = (s.query(EmailLog).filter(EmailLog.kind == "sign_in_code", EmailLog.to_address == to)
                .order_by(EmailLog.id.desc()).first())
        return re.search(r"\n(\d{6})\n", mail.body).group(1) if mail else None


def code_emails():
    with session_scope() as s:
        return s.query(EmailLog).filter(EmailLog.kind == "sign_in_code").count()


def owner_headers(client, email=USMAN):
    token = client.post("/api/v1/staff/login", json={"email": email, "password": DEMO_PASSWORD}).json()["access_token"]
    return {"Authorization": f"Bearer {token}"}


# ---------- guests ----------

def test_a_guest_chats_from_the_documents_without_an_account(client, fake_llm):
    guest = as_guest(client)
    assert guest["role"] == "guest" and guest["name"] == "Guest" and guest["email"] == ""
    assert guest["business"]["slug"] == STORE
    assert client.get("/api/v1/auth/me").json()["id"] == guest["id"]
    with session_scope() as s:
        row = s.get(Customer, guest["id"])
        assert row.role == "guest" and row.password_hash is None and row.email.endswith("@guest.invalid")
    data = chat(client, fake_llm, "How long does delivery take?", [
        tool_call("search_knowledge_base", {"query": "delivery time"}),
        AIMessage(content="Delivery takes 2 to 5 working days. [Delivery and shipping > Delivery times]")])
    assert data["sources"] == ["Delivery and shipping > Delivery times"] and data["needs_verification"] is False
    assert data["turn_id"]                                               # guests can rate answers
    assert client.get(f"/api/v1/sessions/{data['session_id']}/messages").status_code == 200
    # The owner's customer count is real accounts only.
    overview = client.get("/api/v1/setup/business", headers=owner_headers(client)).json()
    assert overview["progress"]["customers"] == 1


def test_guests_cant_reach_any_account_even_if_the_model_tries(client, fake_llm):
    guest = as_guest(client)
    data = chat(client, fake_llm, "Where is my order ORD-2001? Refund my payment PAY-7001", [
        tool_call("get_customer_details", {}),
        tool_call("get_order_payments", {"order_id": "ORD-2001"}, call_id="c2"),
        tool_call("request_refund", {"transaction_id": "PAY-7001", "reason": "late"}, call_id="c3"),
        AIMessage(content="I can't see orders yet: press Verify with your order number below.")])
    assert data["needs_verification"] is True and data["actions"] == [] and data["turn_id"] is None
    assert [t.get("refused") for t in data["tools_used"]] == [True, True, True]      # the details panel says so
    for name in ("get_customer_details", "get_order_payments", "request_refund"):
        [result] = tool_results(data["session_id"], guest["id"], name)
        assert result["error"] == "not_signed_in", name
    with session_scope() as s:
        assert s.query(PendingAction).filter(PendingAction.customer_id == guest["id"]).count() == 0
        assert s.query(ChatTurn).filter(ChatTurn.customer_id == guest["id"]).one().outcome == "verify"
    # Pages that touch an account turn guests away.
    assert client.get("/api/v1/auth/my-data").status_code == 403
    assert client.post("/api/v1/auth/change-password", json={"current_password": "x", "new_password": "y" * 10}).status_code == 403
    assert client.get("/api/v1/actions/ACT-1").status_code == 403


def test_a_guest_who_asks_for_a_person_is_asked_to_verify_first(client, fake_llm):
    guest = as_guest(client)
    data = chat(client, fake_llm, "I want to talk to a person")
    assert data["needs_verification"] is True and data["ticket_id"] is None
    assert "Verify with your order number" in data["response"]
    with session_scope() as s:
        assert s.query(SupportTicket).filter(SupportTicket.customer_id == guest["id"]).count() == 0


def test_the_prompt_tells_the_model_it_is_talking_to_a_guest(client, fake_llm):
    as_guest(client)
    chat(client, fake_llm, "hello", [AIMessage(content="Hello! How can I help?")])
    system = fake_llm.calls[-1][0].content
    assert "This visitor is a guest who hasn't signed in" in system and "Current customer ID" not in system


def test_owners_decide_whether_guests_can_chat(client, fake_llm):
    assert client.get(f"/api/v1/businesses/{STORE}").json()["guest_chat"] is True
    as_guest(client)
    h = owner_headers(client)
    res = client.put("/api/v1/setup/business", json={"guest_chat": False}, headers=h)
    assert res.status_code == 200 and res.json()["business"]["guest_chat"] is False
    assert client.get(f"/api/v1/businesses/{STORE}").json()["guest_chat"] is False
    res = client.post("/api/v1/chat", json={"message": "hi"})
    assert res.status_code == 401 and "sign in" in res.json()["detail"]                # the open guest chat ends
    res = client.post("/api/v1/auth/guest", json={"business": STORE})
    assert res.status_code == 403 and "asks you to sign in" in res.json()["detail"]


def test_guests_have_limits_per_network_and_per_business_per_day(client, fake_llm, monkeypatch):
    monkeypatch.setattr(app.state.guest_start_limiter, "max_events", 2)
    as_guest(client)
    as_guest(client)
    res = client.post("/api/v1/auth/guest", json={"business": STORE})
    assert res.status_code == 429 and "Lots of new chats" in res.json()["detail"]
    monkeypatch.setattr(app.state.guest_daily_limiter, "max_events", 1)
    chat(client, fake_llm, "hello", [AIMessage(content="Hi!")])
    res = client.post("/api/v1/chat", json={"message": "and again"})
    assert res.status_code == 429 and "Sign in with your order number" in res.json()["detail"]


def test_closed_help_pages_take_no_guests(client):
    with session_scope() as s:
        s.get(Business, STORE_ID).verified_at = None
    from app import config
    config.get_settings.cache_clear()
    import os
    os.environ["REQUIRE_EMAIL_VERIFICATION"] = "true"
    try:
        config.get_settings.cache_clear()
        assert client.post("/api/v1/auth/guest", json={"business": STORE}).status_code == 403
    finally:
        os.environ.pop("REQUIRE_EMAIL_VERIFICATION")
        config.get_settings.cache_clear()


def test_guests_without_chats_are_cleaned_up(client, fake_llm):
    idle = visitors.start_guest(STORE_ID).id
    talked = as_guest(client)["id"]
    chat(client, fake_llm, "hello", [AIMessage(content="Hi!")])
    with session_scope() as s:
        for gid in (idle, talked):
            s.get(Customer, gid).created_at = utcnow_naive() - timedelta(days=2)
    counts = privacy.cleanup(app.state.graph.checkpointer, days=180)
    assert counts["guests"] == 1
    with session_scope() as s:
        assert s.get(Customer, idle) is None and s.get(Customer, talked) is not None
        assert s.query(Conversation).filter(Conversation.customer_id == talked).count() == 1


# ---------- order number + code ----------

def ask_code(client, order="ORD-2001", email=FATIMA, business=STORE):
    return client.post("/api/v1/auth/code", json={"business": business, "order_id": order, "email": email})


def verify(client, challenge, code, business=STORE):
    return client.post("/api/v1/auth/code/verify", json={"business": business, "challenge": challenge, "code": code})


def test_an_order_number_and_the_emailed_code_sign_the_customer_in(client):
    res = ask_code(client, order=" ord-2001 ", email="Fatima@Example.com ")
    assert res.status_code == 202 and "If ORD-2001 belongs to an account" in res.json()["note"]
    challenge = res.json()["challenge"]
    code = last_code()
    assert code and len(code) == 6
    with session_scope() as s:
        row = s.get(SignInCode, challenge)
        assert row.customer_id == "CUS-2001" and code not in (row.code_hash or "") and row.attempts == 0
        mail = s.query(EmailLog).filter(EmailLog.kind == "sign_in_code").one()
        assert mail.subject == "Your Neel Threads sign-in code" and "works for 10 minutes" in mail.body
    res = verify(client, challenge, f" {code[:3]} {code[3:]} ")                       # spaces are fine
    assert res.status_code == 200, res.text
    assert res.json()["customer"]["id"] == "CUS-2001" and res.json()["customer"]["role"] == "customer"
    assert client.get("/api/v1/auth/me").json()["name"] == "Fatima Noor"
    with session_scope() as s:
        assert s.get(Customer, "CUS-2001").email_verified_at is not None             # the code proves the address
    again = verify(client, challenge, code)
    assert again.status_code == 400 and "already been used" in again.json()["detail"]


def test_a_mismatch_looks_exactly_like_a_match_and_sends_nothing(client):
    good = ask_code(client)
    for order, email, business in (("ORD-2001", "someone@else.pk", STORE),   # wrong email
                                   ("ORD-9999", FATIMA, STORE),              # no such order
                                   ("ORD-1034", "ali@example.com", STORE),   # another business's order
                                   ("ORD-2001", FATIMA, "acmecloud")):       # right pair, wrong help page
        res = ask_code(client, order, email, business)
        assert res.status_code == 202 and res.json().keys() == good.json().keys()
        assert res.json()["note"] == good.json()["note"].replace("ORD-2001", order)
        bad = verify(client, res.json()["challenge"], "123456", business)
        assert bad.status_code == 400 and bad.json()["detail"].startswith("That code isn't right")
    assert code_emails() == 1


def test_five_wrong_tries_end_the_code_even_for_the_right_one(client):
    challenge = ask_code(client).json()["challenge"]
    code = last_code()
    wrong = "000000" if code != "000000" else "111111"
    answers = [verify(client, challenge, wrong).json()["detail"] for _ in range(5)]
    assert answers[0] == "That code isn't right. Check the email and try again (4 tries left)."
    assert answers[3].endswith("(1 try left).") and answers[4] == "Too many wrong tries. Ask for a new code."
    res = verify(client, challenge, code)
    assert res.status_code == 400 and res.headers["X-Code-Problem"] == "tries"


def test_codes_expire_after_ten_minutes_and_belong_to_their_help_page(client):
    challenge = ask_code(client).json()["challenge"]
    code = last_code()
    assert verify(client, challenge, code, business="acmecloud").json()["detail"].startswith("This code has expired")
    with session_scope() as s:
        s.get(SignInCode, challenge).expires_at = utcnow_naive() - timedelta(seconds=1)
    res = verify(client, challenge, code)
    assert res.status_code == 400 and res.headers["X-Code-Problem"] == "expired"
    assert verify(client, "made-up-challenge", "123456").headers["X-Code-Problem"] == "expired"


def test_three_codes_an_hour_then_quiet_decoys_and_using_one_cancels_the_rest(client):
    challenges = []
    for _ in range(3):
        challenges.append(ask_code(client).json()["challenge"])
    first_code = None
    with session_scope() as s:
        mails = s.query(EmailLog).filter(EmailLog.kind == "sign_in_code").order_by(EmailLog.id).all()
        first_code = re.search(r"\n(\d{6})\n", mails[0].body).group(1)
    fourth = ask_code(client)
    assert fourth.status_code == 202 and code_emails() == 3                       # no 4th email, same answer
    assert verify(client, challenges[2], last_code()).status_code == 200
    res = verify(client, challenges[0], first_code)
    assert res.status_code == 400 and res.headers["X-Code-Problem"] == "used"       # the others are cancelled


def test_bad_input_limits_and_the_owner_switch(client, monkeypatch):
    assert ask_code(client, order="!!").status_code == 422
    assert ask_code(client, email="not-an-email").status_code == 422
    monkeypatch.setattr(app.state.code_limiter, "max_events", 1)
    assert ask_code(client).status_code == 202
    res = ask_code(client)
    assert res.status_code == 429 and "several codes" in res.json()["detail"]
    app.state.code_limiter.reset()
    monkeypatch.setattr(app.state.code_limiter, "max_events", 10)
    client.put("/api/v1/setup/business", json={"code_sign_in": False}, headers=owner_headers(client))
    assert client.get(f"/api/v1/businesses/{STORE}").json()["code_sign_in"] is False
    res = ask_code(client)
    assert res.status_code == 403 and "doesn't offer sign-in with an order number" in res.json()["detail"]


def test_team_accounts_and_disabled_customers_never_get_codes(client):
    with session_scope() as s:
        s.get(Customer, "CUS-2001").disabled_at = utcnow_naive()
    ask_code(client)
    assert code_emails() == 0


def test_a_guest_verifies_and_carries_on_as_the_customer(client, fake_llm):
    as_guest(client)
    data = chat(client, fake_llm, "where is ORD-2001?", [tool_call("get_customer_details", {}),
                                                         AIMessage(content="Please verify first.")])
    assert data["needs_verification"]
    challenge = ask_code(client).json()["challenge"]
    res = verify(client, challenge, last_code())
    assert res.status_code == 200
    # The session cookie is now Fatima's, for a day at most.
    assert client.get("/api/v1/auth/me").json()["role"] == "customer"
    from datetime import datetime, timezone
    expires = datetime.fromisoformat(res.json()["expires_at"].replace("Z", "+00:00"))
    assert expires - datetime.now(timezone.utc) <= timedelta(minutes=visitors.CODE_SESSION_MINUTES)
    data = chat(client, fake_llm, "billing: where is ORD-2001?", [tool_call("get_customer_details", {}),
                                                                  AIMessage(content="ORD-2001 is Processing.")])
    assert data["needs_verification"] is False
    [details] = tool_results(data["session_id"], "CUS-2001", "get_customer_details")
    assert "ORD-2001" in json.dumps(details)


def test_old_codes_are_cleaned_up(client):
    ask_code(client)
    with session_scope() as s:
        s.query(SignInCode).update({SignInCode.created_at: utcnow_naive() - timedelta(days=2)})
    assert privacy.cleanup(app.state.graph.checkpointer, days=180)["sign_in_codes"] == 1
