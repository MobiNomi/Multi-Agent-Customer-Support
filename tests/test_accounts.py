"""Accounts by email: forgot and reset password, change password, owners confirming their email, team invites.

Emails go to the console backend, so the tests read the links from the test outbox like a person would.
"""
import re
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app.database.connection import session_scope
from app.database.models import AccountLink, Business, Customer, EmailLog
from app.main import app
from tests.helpers import ALI, DEMO_PASSWORD

FATIMA = "fatima@example.com"
USMAN = "owner@neelthreads.example"
NEW_PASSWORD = "a-brand-new-pass-42"


@pytest.fixture
def anon():
    with TestClient(app) as c:
        yield c


def outbox(client):
    return client.get("/api/v1/dev/outbox").json()


def last_link(client, kind):
    """The secret from the newest email of this kind, as a person would copy it from the link."""
    mail = next(m for m in outbox(client) if m["kind"] == kind)
    return re.search(r"/account#\w+=([\w-]+)", mail["body"]).group(1), mail


def forgot(client, email, **extra):
    return client.post("/api/v1/account/forgot-password", json={"email": email, **extra})


def login(client, email, password, business=None):
    body = {"email": email, "password": password}
    if business:
        body["business"] = business
    return client.post("/api/v1/auth/login", json=body)


# ---------- forgot / reset password ----------

def test_customer_resets_a_forgotten_password(anon):
    res = forgot(anon, FATIMA, business="neel-threads")
    assert res.status_code == 202 and "If that email has an account" in res.json()["detail"]
    secret, mail = last_link(anon, "reset_password")
    assert mail["to"] == FATIMA and mail["subject"] == "Reset your Neel Threads password"
    assert "expires in 1 hour" in mail["body"] and mail["body"].count(secret) == 1

    info = anon.post("/api/v1/account/links/check", json={"token": secret, "purpose": "reset_password"}).json()
    assert info == {"purpose": "reset_password", "name": "Fatima Noor", "email_hint": "f***@example.com",
                    "business_name": "Neel Threads", "role": "customer"}

    weak = anon.post("/api/v1/account/reset-password", json={"token": secret, "password": "short"})
    assert weak.status_code == 422                                   # a weak password doesn't use the link up
    res = anon.post("/api/v1/account/reset-password", json={"token": secret, "password": NEW_PASSWORD})
    assert res.status_code == 200 and res.json()["redirect"] == "/b/neel-threads"
    assert anon.get("/api/v1/auth/me").json()["name"] == "Fatima Noor"          # signed in straight away

    assert login(anon, FATIMA, DEMO_PASSWORD, "neel-threads").status_code == 401
    assert login(anon, FATIMA, NEW_PASSWORD, "neel-threads").status_code == 200
    again = anon.post("/api/v1/account/reset-password", json={"token": secret, "password": "another-pass-99"})
    assert again.status_code == 410 and "already been used" in again.json()["detail"]


def test_reset_signs_out_every_other_session(anon):
    old = login(anon, ALI, DEMO_PASSWORD).json()["access_token"]
    forgot(anon, ALI)
    secret, _ = last_link(anon, "reset_password")
    anon.post("/api/v1/account/reset-password", json={"token": secret, "password": NEW_PASSWORD})
    assert anon.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {old}"}).status_code == 401


def test_forgot_password_never_reveals_who_has_an_account(anon):
    answers = {forgot(anon, e, **extra).json()["detail"] for e, extra in [
        (ALI, {}), ("nobody@example.com", {}), (FATIMA, {}),            # Fatima isn't AcmeCloud's customer
        (USMAN, {"team": True}), (ALI, {"team": True})]}                # Ali isn't a team member
    assert len(answers) == 1
    assert [m["to"] for m in outbox(anon)] == [USMAN, ALI]                # only real accounts get an email


def test_team_members_reset_through_the_console(anon):
    forgot(anon, USMAN, team=True)
    secret, mail = last_link(anon, "reset_password")
    res = anon.post("/api/v1/account/reset-password", json={"token": secret, "password": NEW_PASSWORD})
    assert res.json()["redirect"] == "/staff"
    assert anon.get("/api/v1/staff/me").json()["email"] == USMAN          # staff cookie, not customer cookie


def test_reset_links_expire_and_are_rate_limited(anon):
    forgot(anon, ALI)
    first, _ = last_link(anon, "reset_password")
    forgot(anon, ALI)
    second, _ = last_link(anon, "reset_password")
    check = lambda t: anon.post("/api/v1/account/links/check", json={"token": t, "purpose": "reset_password"})
    assert check(first).status_code == 200 and check(second).status_code == 200     # asking twice breaks nothing
    with session_scope() as s:
        for link in s.query(AccountLink):
            link.expires_at = link.expires_at - timedelta(hours=2)
    dead = check(second)
    assert dead.status_code == 410 and dead.json()["reason"] == "expired"          # an hour later: expired
    assert "work for 1 hour" in dead.json()["detail"] and dead.json()["can_renew"] is True

    forgot(anon, ALI)                                  # third request this hour: still answered, but no email
    assert sum(m["kind"] == "reset_password" for m in outbox(anon)) == 3
    forgot(anon, ALI)
    assert sum(m["kind"] == "reset_password" for m in outbox(anon)) == 3
    made_up = check("made-up-token")
    assert made_up.status_code == 410 and made_up.json()["reason"] == "unknown"
    assert made_up.json()["can_renew"] is False and "cut long links" in made_up.json()["detail"]
    assert anon.post("/api/v1/account/links/check", json={"token": second, "purpose": "invite"}).status_code == 410


def test_links_are_stored_only_as_hashes(anon):
    forgot(anon, ALI)
    secret, _ = last_link(anon, "reset_password")
    with session_scope() as s:
        assert all(secret not in (link.token_hash or "") for link in s.query(AccountLink))
        assert len(s.query(AccountLink).one().token_hash) == 64


def test_removed_team_members_cant_reset(anon):
    usman = {"Authorization": "Bearer " + anon.post("/api/v1/staff/login", json={
        "email": USMAN, "password": DEMO_PASSWORD}).json()["access_token"]}
    member = anon.post("/api/v1/setup/team", headers=usman, json={"name": "Sana", "email": "sana@shop.example",
                                                                  "password": "agent-pass-123"}).json()
    forgot(anon, "sana@shop.example", team=True)
    secret, _ = last_link(anon, "reset_password")
    anon.post(f"/api/v1/setup/team/{member['id']}/disable", headers=usman)
    res = anon.post("/api/v1/account/reset-password", json={"token": secret, "password": NEW_PASSWORD})
    assert res.status_code == 410


def test_forgot_password_is_rate_limited_per_network(anon):
    for i in range(10):
        assert forgot(anon, f"person{i}@example.com").status_code == 202
    assert forgot(anon, "one-more@example.com").status_code == 429


# ---------- change password ----------

def test_signed_in_people_change_their_password(anon):
    login(anon, ALI, DEMO_PASSWORD)
    other_device = login(anon, ALI, DEMO_PASSWORD).json()["access_token"]
    wrong = anon.post("/api/v1/auth/change-password", json={"current_password": "nope", "new_password": NEW_PASSWORD})
    assert wrong.status_code == 400
    same = anon.post("/api/v1/auth/change-password", json={"current_password": DEMO_PASSWORD,
                                                           "new_password": DEMO_PASSWORD})
    assert same.status_code == 422
    res = anon.post("/api/v1/auth/change-password", json={"current_password": DEMO_PASSWORD,
                                                          "new_password": NEW_PASSWORD})
    assert res.status_code == 200
    assert anon.get("/api/v1/auth/me").status_code == 200                         # this device stays signed in
    assert anon.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {other_device}"}).status_code == 401
    assert login(anon, ALI, NEW_PASSWORD).status_code == 200

    anon.post("/api/v1/staff/login", json={"email": USMAN, "password": DEMO_PASSWORD})
    res = anon.post("/api/v1/staff/change-password", json={"current_password": DEMO_PASSWORD,
                                                           "new_password": NEW_PASSWORD})
    assert res.status_code == 200 and res.json()["redirect"] == "/staff"


def test_guessing_the_current_password_locks_the_account(anon):
    login(anon, ALI, DEMO_PASSWORD)
    for _ in range(4):
        assert anon.post("/api/v1/auth/change-password", json={"current_password": "guess",
                                                               "new_password": NEW_PASSWORD}).status_code == 400
    assert anon.post("/api/v1/auth/change-password", json={"current_password": "guess",
                                                           "new_password": NEW_PASSWORD}).status_code == 429
    assert login(anon, ALI, DEMO_PASSWORD).status_code == 429                    # sign-in is locked too


# ---------- owners confirm their email ----------

def signup(client, email="ahsan@chaicorner.example"):
    return client.post("/api/v1/setup/signup", json={
        "business_name": "Chai Corner", "owner_name": "Ahsan Raza", "email": email,
        "password": "chai-corner-2026", "currency": "PKR"})


def test_a_new_business_opens_when_the_owner_confirms_their_email(anon):
    assert signup(anon).status_code == 201
    secret, mail = last_link(anon, "verify_email")
    assert mail["to"] == "ahsan@chaicorner.example" and "Chai Corner" in mail["subject"]
    assert anon.get("/api/v1/businesses/chai-corner").json()["open"] is False
    register = {"name": "Hira", "email": "hira@gmail.com", "password": "my-strong-pass", "business": "chai-corner"}
    assert anon.post("/api/v1/auth/register", json=register).status_code == 403
    assert anon.get("/api/v1/setup/business").status_code == 200                  # the owner can still set up

    res = anon.post("/api/v1/account/verify-email", json={"token": secret})
    assert res.status_code == 200 and "now open" in res.json()["detail"] and res.json()["redirect"] == "/setup"
    assert anon.get("/api/v1/businesses/chai-corner").json()["open"] is True
    assert anon.get("/api/v1/setup/business").json()["progress"]["email_confirmed"] is True
    assert anon.post("/api/v1/auth/register", json=register).status_code == 201
    assert anon.post("/api/v1/account/verify-email", json={"token": secret}).status_code == 410


def test_owner_can_ask_for_the_confirmation_again(anon):
    signup(anon)
    first, _ = last_link(anon, "verify_email")
    for _ in range(2):
        assert anon.post("/api/v1/setup/verification-email").status_code == 200
    assert anon.post("/api/v1/setup/verification-email").status_code == 429     # 3 an hour, then wait
    latest, _ = last_link(anon, "verify_email")
    assert anon.post("/api/v1/account/verify-email", json={"token": first}).status_code == 200   # any of them works
    assert anon.post("/api/v1/account/verify-email", json={"token": latest}).status_code == 410  # ...once
    assert anon.post("/api/v1/setup/verification-email").status_code == 409     # already open


def test_admin_made_businesses_and_existing_ones_are_open():
    from app.business.service import create_business, get_by_slug
    create_business("Dhaba Foods", "Kamran", "kamran@dhaba.example", "dhaba-pass-123", verified=True)
    assert get_by_slug("dhaba-foods").is_open and get_by_slug("neel-threads").is_open


def test_email_confirmation_can_be_turned_off(anon, monkeypatch):
    from app import config
    monkeypatch.setenv("REQUIRE_EMAIL_VERIFICATION", "false")
    config.get_settings.cache_clear()
    signup(anon)
    assert anon.get("/api/v1/businesses/chai-corner").json()["open"] is True


# ---------- team invites ----------

def owner_headers(client):
    token = client.post("/api/v1/staff/login", json={"email": USMAN, "password": DEMO_PASSWORD}).json()["access_token"]
    return {"Authorization": f"Bearer {token}"}


def test_owner_invites_a_team_member_who_chooses_their_own_password(anon):
    usman = owner_headers(anon)
    res = anon.post("/api/v1/setup/team", headers=usman, json={"name": "Sana Iqbal", "email": "sana@neelthreads.example"})
    assert res.status_code == 201
    member = res.json()
    assert member["status"] == "invited" and "/account#invite=" in member["invite_link"]
    secret, mail = last_link(anon, "invite")
    assert mail["to"] == "sana@neelthreads.example" and mail["subject"] == "Usman Tariq invited you to Neel Threads support"
    assert member["invite_link"].endswith(secret)                     # the owner can also send it by WhatsApp

    # They can't sign in until they've chosen a password with the link.
    assert anon.post("/api/v1/staff/login", json={"email": "sana@neelthreads.example",
                                                  "password": "anything-123"}).status_code == 401
    info = anon.post("/api/v1/account/links/check", json={"token": secret, "purpose": "invite"}).json()
    assert info["business_name"] == "Neel Threads" and info["role"] == "staff"

    res = anon.post("/api/v1/account/accept-invite", json={"token": secret, "password": "sana-own-pass-7"})
    assert res.status_code == 200 and res.json()["redirect"] == "/staff"
    assert anon.get("/api/v1/staff/me").json()["email"] == "sana@neelthreads.example"
    team = {m["email"]: m["status"] for m in anon.get("/api/v1/setup/team", headers=usman).json()}
    assert team["sana@neelthreads.example"] == "active"
    assert anon.post("/api/v1/account/accept-invite", json={"token": secret, "password": "x-pass-123456"}).status_code == 410


def test_owner_can_send_a_new_invite_link_and_cancel_an_invite(anon):
    usman = owner_headers(anon)
    member = anon.post("/api/v1/setup/team", headers=usman, json={"name": "Bilal", "email": "bilal@neelthreads.example"}).json()
    first, _ = last_link(anon, "invite")
    res = anon.post(f"/api/v1/setup/team/{member['id']}/invite-link", headers=usman)
    assert res.status_code == 200 and res.json()["member"]["status"] == "invited"
    second, _ = last_link(anon, "invite")
    check = lambda t: anon.post("/api/v1/account/links/check", json={"token": t, "purpose": "invite"}).status_code
    assert check(first) == 200 and check(second) == 200          # the first email still works too

    anon.post(f"/api/v1/setup/team/{member['id']}/disable", headers=usman)          # cancel the invite
    assert check(second) == 410
    me = next(m for m in anon.get("/api/v1/setup/team", headers=usman).json() if m["is_you"])
    assert anon.post(f"/api/v1/setup/team/{me['id']}/invite-link", headers=usman).status_code == 404


def test_an_invited_owner_doesnt_count_as_a_second_owner_until_they_join(anon):
    usman = owner_headers(anon)
    anon.post("/api/v1/setup/team", headers=usman, json={"name": "Zara", "email": "zara@neelthreads.example",
                                                         "role": "owner"})
    me = next(m for m in anon.get("/api/v1/setup/team", headers=usman).json() if m["is_you"])
    # Usman can't hand over and step down to someone who hasn't joined yet.
    assert anon.post(f"/api/v1/setup/team/{me['id']}/role", headers=usman, json={"role": "staff"}).status_code == 409


def test_invites_need_a_valid_name_and_email(anon):
    usman = owner_headers(anon)
    assert anon.post("/api/v1/setup/team", headers=usman, json={"name": "", "email": "x@shop.example"}).status_code == 422
    assert anon.post("/api/v1/setup/team", headers=usman, json={"name": "X", "email": "not-an-email"}).status_code == 422
    assert anon.post("/api/v1/setup/team", headers=usman, json={"name": "X", "email": "staff@acmecloud.example"}).status_code == 409


# ---------- the email system ----------

def test_outbox_only_exists_in_demo_mode_with_the_console_backend(anon, monkeypatch):
    from app import config
    forgot(anon, ALI)
    page = anon.get("/dev/outbox")
    assert page.status_code == 200 and "Reset your AcmeCloud password" in page.text and "<a href=" in page.text
    monkeypatch.setenv("DEMO_MODE", "false")
    config.get_settings.cache_clear()
    assert anon.get("/dev/outbox").status_code == 404 and anon.get("/api/v1/dev/outbox").status_code == 404


def test_smtp_backend_sends_and_never_stores_the_text(monkeypatch):
    from app import config
    from app.email import service
    sent = []

    class FakeSMTP:
        def __init__(self, host, port, timeout):
            sent.append(("connect", host, port))

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def starttls(self, context):
            sent.append(("starttls",))

        def login(self, user, password):
            sent.append(("login", user))

        def send_message(self, msg):
            sent.append(("send", msg["To"], msg["Subject"], msg["From"]))

    monkeypatch.setattr(service.smtplib, "SMTP", FakeSMTP)
    for key, value in {"EMAIL_BACKEND": "smtp", "SMTP_HOST": "smtp.example.com", "SMTP_USERNAME": "mailer",
                       "SMTP_PASSWORD": "secret", "SMTP_FROM": "Support <help@example.com>"}.items():
        monkeypatch.setenv(key, value)
    config.get_settings.cache_clear()
    status = service.send(service.Email(to="ali@shop.pk", subject="Hello", text="secret link", kind="test",
                                        sender_name="Neel Threads"))
    assert status == "sent"
    assert sent == [("connect", "smtp.example.com", 587), ("starttls",), ("login", "mailer"),
                    ("send", "ali@shop.pk", "Hello", "Neel Threads <help@example.com>")]
    with session_scope() as s:
        row = s.query(EmailLog).one()
        assert row.status == "sent" and row.body is None
    # Test addresses (the demo accounts, guests) are never handed to the mail server: they would bounce.
    for address in ("ali@example.com", "gst-1@guest.invalid"):
        assert service.send(service.Email(to=address, subject="Code", text="123456", kind="test")) == "logged"
    assert len(sent) == 4
    assert [m["to"] for m in service.outbox()] == ["gst-1@guest.invalid", "ali@example.com"]   # never the real one


def test_a_failing_mail_server_doesnt_break_the_request(anon, monkeypatch):
    from app import config
    from app.email import service

    def broken(*a, **k):
        raise OSError("connection refused")

    monkeypatch.setattr(service.smtplib, "SMTP", broken)
    monkeypatch.setenv("EMAIL_BACKEND", "smtp")
    monkeypatch.setenv("SMTP_HOST", "smtp.example.com")
    config.get_settings.cache_clear()
    with session_scope() as s:            # a real-looking address: test addresses are never sent at all
        s.query(Customer).filter(Customer.email == ALI).update({Customer.email: "ali@shop.pk"})
    assert forgot(anon, "ali@shop.pk").status_code == 202
    with session_scope() as s:
        row = s.query(EmailLog).one()
        assert row.status == "failed" and "connection refused" in row.error


def test_account_page_is_served_without_referrer_or_caching(anon):
    res = anon.get("/account")
    assert res.status_code == 200 and res.headers["referrer-policy"] == "no-referrer"
    assert res.headers["cache-control"] == "no-store"


def test_old_databases_keep_their_businesses_open(tmp_path, monkeypatch):
    """Adding the verified_at column must not close businesses that already existed."""
    from sqlalchemy import create_engine, text
    from app import config
    from app.database import connection
    url = f"sqlite:///{tmp_path / 'v20.db'}"
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE businesses (id VARCHAR PRIMARY KEY, slug VARCHAR NOT NULL UNIQUE, "
                          "name VARCHAR NOT NULL, bot_name VARCHAR NOT NULL, about VARCHAR NOT NULL, tone VARCHAR "
                          "NOT NULL, greeting VARCHAR NOT NULL, support_email VARCHAR, currency VARCHAR NOT NULL, "
                          "knowledge_version INTEGER NOT NULL, created_at DATETIME, updated_at DATETIME)"))
        conn.execute(text("INSERT INTO businesses VALUES ('BIZ-1', 'old-shop', 'Old Shop', 'Bot', '', 'friendly', "
                          "'', NULL, 'PKR', 0, NULL, NULL)"))
    engine.dispose()
    monkeypatch.setenv("DATABASE_URL", url)
    config.get_settings.cache_clear()
    connection.reset_engine()
    connection.init_db()
    with session_scope() as s:
        assert s.get(Business, "BIZ-1").verified_at is not None
    connection.init_db()     # and a business created later, unconfirmed, stays closed after a restart
    with session_scope() as s:
        s.add(Business(id="BIZ-2", slug="new-shop", name="New", knowledge_version=0))
    connection.init_db()
    with session_scope() as s:
        assert s.get(Business, "BIZ-2").verified_at is None


# ---------- links that keep working, and a new one when they don't ----------

def check_link(client, token, purpose="reset_password"):
    return client.post("/api/v1/account/links/check", json={"token": token, "purpose": purpose})


def renew(client, token, purpose="reset_password"):
    return client.post("/api/v1/account/links/renew", json={"token": token, "purpose": purpose})


def test_using_one_link_cancels_the_others_from_the_same_person(anon):
    forgot(anon, ALI)
    first, _ = last_link(anon, "reset_password")
    forgot(anon, ALI)
    second, _ = last_link(anon, "reset_password")
    assert anon.post("/api/v1/account/reset-password", json={"token": first, "password": NEW_PASSWORD}).status_code == 200
    dead = check_link(anon, second)
    assert dead.status_code == 410 and dead.json()["reason"] == "used"
    assert "sign in with that password" in dead.json()["detail"] and dead.json()["sign_in"] == "/b/acmecloud"


def test_an_expired_reset_link_can_email_a_new_one_to_the_same_account(anon):
    forgot(anon, FATIMA, business="neel-threads")
    old, _ = last_link(anon, "reset_password")
    with session_scope() as s:
        for link in s.query(AccountLink):
            link.expires_at = link.expires_at - timedelta(hours=2)
    dead = check_link(anon, old).json()
    assert dead["reason"] == "expired" and dead["can_renew"] and dead["sign_in"] == "/b/neel-threads"
    res = renew(anon, old)
    assert res.status_code == 202 and res.json()["sent"] is True and "f***@example.com" in res.json()["detail"]
    fresh, mail = last_link(anon, "reset_password")
    assert fresh != old and mail["to"] == FATIMA                      # to the account's own address only
    assert check_link(anon, fresh).status_code == 200


def test_renewing_respects_the_hourly_limit_and_unknown_links(anon):
    forgot(anon, ALI)
    token, _ = last_link(anon, "reset_password")
    assert renew(anon, token).json()["sent"] is True
    assert renew(anon, token).json()["sent"] is True
    over = renew(anon, token).json()                                  # a 4th reset email this hour
    assert over["sent"] is False and "several links" in over["detail"]
    unknown = renew(anon, "cut-off-tok")
    assert unknown.status_code == 202 and unknown.json()["sent"] is False


def test_a_used_confirmation_link_says_the_email_is_already_confirmed(anon):
    signup(anon)
    secret, _ = last_link(anon, "verify_email")
    assert anon.post("/api/v1/account/verify-email", json={"token": secret}).status_code == 200
    dead = check_link(anon, secret, "verify_email").json()
    assert "already confirmed" in dead["detail"] and dead["can_renew"] is False and dead["sign_in"] == "/setup"


def test_an_expired_invite_can_be_sent_again_by_the_invited_person(anon):
    usman = owner_headers(anon)
    anon.post("/api/v1/setup/team", headers=usman, json={"name": "Bilal", "email": "bilal@neelthreads.example"})
    old, _ = last_link(anon, "invite")
    with session_scope() as s:
        for link in s.query(AccountLink):
            link.expires_at = link.expires_at - timedelta(days=8)
    assert check_link(anon, old, "invite").json()["can_renew"] is True
    res = renew(anon, old, "invite")
    assert res.json()["sent"] is True
    fresh, mail = last_link(anon, "invite")
    assert mail["to"] == "bilal@neelthreads.example" and "Usman Tariq invited you" in mail["subject"]
    anon.post("/api/v1/account/accept-invite", json={"token": fresh, "password": "bilal-own-pass-1"})
    joined = renew(anon, old, "invite").json()
    assert joined["sent"] is False and "already joined" in joined["detail"]


def test_emails_with_links_have_a_button_and_a_testing_note_for_local_addresses():
    from app.email.service import Email, html_body, local_note, plain_text
    url = "http://127.0.0.1:8000/account#reset=abc_DEF-123"
    mail = Email(to="a@b.pk", subject="Reset", text=f"Hi,\n\nChoose a new password here:\n\n{url}\n\nThanks.",
                 kind="reset_password", action_url=url, action_label="Choose a new password")
    body = html_body(mail)
    assert f'href="{url}"' in body and ">Choose a new password</a>" in body
    assert "Button not working? Copy this address" in body and "only in a browser" in body
    assert "Testing note" in plain_text(mail) and url in plain_text(mail)
    live = Email(to="a@b.pk", subject="Reset", text="Hi", kind="reset_password",
                 action_url="https://help.shop.pk/account#reset=abc")
    assert local_note(live) is None and "Testing note" not in html_body(live)
    plain = Email(to="a@b.pk", subject="Test", text="Hello", kind="test")
    assert html_body(plain) is None and plain_text(plain) == "Hello"
