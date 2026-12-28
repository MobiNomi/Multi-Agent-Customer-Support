"""Running for real: email providers (SMTP, Resend, Brevo), plain-language email errors, the production
safety check, browser security headers, and the backup AI model."""
import smtplib
import socket
import sys

from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

from app import config
from app.database.connection import session_scope
from app.database.models import EmailLog
from app.email import service
from app.email.service import Email
from app.production import checks, enforce, UnsafeProductionSettings
from tests.fakes import FakeLLM
from tests.helpers import sign_in

MAIL = Email(to="ali@example.com", subject="Hello", text="the link", kind="test", sender_name="Neel Threads")


def use(monkeypatch, **env):
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    config.get_settings.cache_clear()


class Recorder:
    """Stands in for httpx.post and remembers the request."""

    def __init__(self, status=200, body=None):
        self.status, self.body, self.calls = status, body or {"id": "msg_1"}, []

    def __call__(self, url, headers=None, json=None, timeout=None):
        self.calls.append({"url": url, "headers": headers, "json": json, "timeout": timeout})
        return httpx.Response(self.status, json=self.body, request=httpx.Request("POST", url))


# ---------- providers ----------

def test_resend_sends_over_https(monkeypatch):
    use(monkeypatch, EMAIL_BACKEND="resend", RESEND_API_KEY="re_test", EMAIL_FROM="Support <help@shop.pk>")
    post = Recorder()
    monkeypatch.setattr(service.httpx, "post", post)
    assert service.send(MAIL) == "sent"
    call = post.calls[0]
    assert call["url"] == "https://api.resend.com/emails"
    assert call["headers"]["Authorization"] == "Bearer re_test"
    assert call["json"] == {"from": "Neel Threads <help@shop.pk>", "to": ["ali@example.com"], "subject": "Hello",
                            "text": "the link"}
    with session_scope() as s:
        row = s.query(EmailLog).one()
        assert row.status == "sent" and row.body is None          # real emails' text is never stored


def test_brevo_sends_over_https(monkeypatch):
    use(monkeypatch, EMAIL_BACKEND="brevo", BREVO_API_KEY="xkeysib-test", EMAIL_FROM="help@shop.pk")
    post = Recorder(status=201, body={"messageId": "<1@brevo>"})
    monkeypatch.setattr(service.httpx, "post", post)
    assert service.send(MAIL) == "sent"
    call = post.calls[0]
    assert call["url"] == "https://api.brevo.com/v3/smtp/email" and call["headers"]["api-key"] == "xkeysib-test"
    assert call["json"] == {"sender": {"name": "Neel Threads", "email": "help@shop.pk"},
                            "to": [{"email": "ali@example.com"}], "subject": "Hello", "textContent": "the link"}


@pytest.mark.parametrize("backend,status,message,words", [
    ("resend", 403, "You can only send testing emails to your own email address", "Verify your domain"),
    ("resend", 401, "API key is invalid", "API key is wrong"),
    ("brevo", 400, "sender is not valid", "Verify the sender"),
])
def test_provider_refusals_are_explained(monkeypatch, backend, status, message, words):
    use(monkeypatch, EMAIL_BACKEND=backend, RESEND_API_KEY="re_x", BREVO_API_KEY="xkeysib-x", EMAIL_FROM="a@shop.pk")
    monkeypatch.setattr(service.httpx, "post", Recorder(status=status, body={"message": message}))
    assert service.send(MAIL) == "failed"
    with session_scope() as s:
        assert words in s.query(EmailLog).one().error


def test_missing_keys_are_reported(monkeypatch):
    use(monkeypatch, EMAIL_BACKEND="resend")
    with pytest.raises(service.EmailError, match="RESEND_API_KEY is not set"):
        service.deliver(MAIL)


def test_gmail_wrong_password_and_blocked_ports_are_explained(monkeypatch):
    use(monkeypatch, EMAIL_BACKEND="smtp", SMTP_HOST="smtp.gmail.com")
    auth = smtplib.SMTPAuthenticationError(535, b"Username and Password not accepted")
    assert "App Password" in service.explain(auth)
    assert "resend or brevo" in service.explain(socket.timeout("timed out"))
    assert "resend or brevo" in service.explain(ConnectionRefusedError(111, "Connection refused"))
    assert "EMAIL_FROM" in service.explain(smtplib.SMTPSenderRefused(553, b"not allowed", "x@example.com"))


def test_gmail_username_is_the_sender_when_email_from_is_empty(monkeypatch):
    for key in ("EMAIL_FROM", "SMTP_FROM"):
        monkeypatch.delenv(key, raising=False)
    use(monkeypatch, SMTP_USERNAME="techies@gmail.com")
    assert config.get_settings().smtp_from == "techies@gmail.com"


def test_email_check_without_sending(monkeypatch):
    assert service.check()[0] is False and "console" in service.check()[1]
    use(monkeypatch, EMAIL_BACKEND="brevo")
    assert service.check() == (False, "EMAIL_BACKEND=brevo but BREVO_API_KEY is not set")
    use(monkeypatch, BREVO_API_KEY="xkeysib-x")
    assert service.check()[0] is True


# ---------- the test-email command ----------

def run_script(monkeypatch, capsys, *args):
    from scripts import send_test_email
    monkeypatch.setattr(sys, "argv", ["send_test_email", *args])
    code = send_test_email.main()
    return code, capsys.readouterr().out


def test_send_test_email_explains_setup_when_nothing_is_configured(monkeypatch, capsys):
    code, out = run_script(monkeypatch, capsys, "me@gmail.com")
    assert code == 1 and "EMAIL_BACKEND is \"console\"" in out and "SMTP_HOST=smtp.gmail.com" in out


def test_send_test_email_success_and_failure(monkeypatch, capsys):
    use(monkeypatch, EMAIL_BACKEND="resend", RESEND_API_KEY="re_x", EMAIL_FROM="help@shop.pk")
    monkeypatch.setattr(service.httpx, "post", Recorder())
    code, out = run_script(monkeypatch, capsys, "me@gmail.com")
    assert code == 0 and "Sent." in out
    monkeypatch.setattr(service.httpx, "post", Recorder(status=401, body={"message": "API key is invalid"}))
    code, out = run_script(monkeypatch, capsys, "me@gmail.com")
    assert code == 1 and "FAILED" in out and "create a new one" in out


# ---------- production safety ----------

SAFE = dict(APP_ENV="production", AUTH_SECRET="x" * 48, DEMO_MODE="false", SEED_DEMO_DATA="false",
            COOKIE_SECURE="true", PUBLIC_BASE_URL="https://support.shop.pk", EMAIL_BACKEND="resend",
            RESEND_API_KEY="re_x", EMAIL_FROM="Support <no-reply@shop.pk>", GROQ_API_KEY="gsk_x",
            DATABASE_URL="postgresql://u:p@db/support", LLM_FALLBACK_MODEL="openai/gpt-oss-120b")


def test_development_defaults_are_not_production_ready():
    settings = config.get_settings()
    failing = {c.label for c in checks(settings) if c.required and not c.ok}
    assert {"Demo mode is off", "Emails are really sent (password resets, confirmations, invites)",
            "Sign-in cookies are sent over HTTPS only"} <= failing
    # The tests run on SQLite, or on Postgres when TEST_DATABASE_URL is set.
    assert ("The database is Postgres" in failing) == settings.database_url.startswith("sqlite")


def test_a_safe_configuration_passes(monkeypatch):
    use(monkeypatch, **SAFE)
    assert [c.label for c in checks(config.get_settings()) if not c.ok] == []
    enforce(config.get_settings())


@pytest.mark.parametrize("change,label", [
    ({"DEMO_MODE": "true"}, "Demo mode is off"),
    ({"AUTH_SECRET": "short"}, "AUTH_SECRET is a long random secret"),
    ({"EMAIL_BACKEND": "console"}, "Emails are really sent"),
    ({"PUBLIC_BASE_URL": "http://support.shop.pk"}, "PUBLIC_BASE_URL is your site's https:// address"),
    ({"EMAIL_FROM": "no-reply@example.com"}, "EMAIL_FROM is a real sender address"),
    ({"CORS_ORIGINS": "*"}, "No website can call the API"),
    ({"DATABASE_URL": "sqlite:///x.db"}, "The database is Postgres"),
])
def test_production_refuses_each_unsafe_setting(monkeypatch, change, label):
    use(monkeypatch, **{**SAFE, **change})
    with pytest.raises(UnsafeProductionSettings, match=label.split(" (")[0]):
        enforce(config.get_settings())


def test_sqlite_can_be_allowed_on_a_permanent_disk(monkeypatch):
    use(monkeypatch, **{**SAFE, "DATABASE_URL": "sqlite:///x.db", "ALLOW_SQLITE_IN_PRODUCTION": "true"})
    enforce(config.get_settings())


def test_the_app_wont_start_in_production_with_demo_settings(monkeypatch):
    use(monkeypatch, APP_ENV="production")
    from app.main import app
    with pytest.raises(UnsafeProductionSettings):
        with TestClient(app):
            pass


def test_check_production_script(monkeypatch, capsys):
    from scripts import check_production
    assert check_production.main() == 1
    assert "[MUST] Demo mode is off" in capsys.readouterr().out
    use(monkeypatch, **SAFE)
    assert check_production.main() == 0


# ---------- browser protections ----------

def test_security_headers(monkeypatch):
    from app.main import app
    with TestClient(app) as client:
        res = client.get("/")
        assert res.headers["x-content-type-options"] == "nosniff" and res.headers["x-frame-options"] == "DENY"
        assert "strict-transport-security" not in res.headers                # not on plain http in development
        assert client.get("/account").headers["referrer-policy"] == "no-referrer"   # its own, stricter value


def test_hsts_in_production(monkeypatch):
    from app.main import app
    with TestClient(app) as client:
        monkeypatch.setenv("APP_ENV", "production")
        config.get_settings.cache_clear()
        assert client.get("/health").headers["strict-transport-security"].startswith("max-age=31536000")


# ---------- backup AI model ----------

def _rate_limit():
    import groq
    request = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
    return groq.RateLimitError("rate limited", response=httpx.Response(429, request=request), body=None)


def test_backup_model_answers_when_the_main_one_is_busy(monkeypatch, fake_llm):
    backup = FakeLLM([AIMessage(content="Annual plans can be refunded within 14 days. [Refund policy > Annual plans]")])
    monkeypatch.setattr("app.llm.get_fallback_llm", lambda: backup)
    fake_llm.agent_replies = [_rate_limit()]
    from app.main import app
    with TestClient(app) as client:
        sign_in(client)
        res = client.post("/api/v1/chat", json={"message": "Can I get a refund on my yearly plan?"})
    assert res.status_code == 200 and "14 days" in res.json()["response"]
    assert len(backup.calls) == 1


def test_backup_model_isnt_used_for_other_errors(monkeypatch, fake_llm):
    backup = FakeLLM([AIMessage(content="should not be used")])
    monkeypatch.setattr("app.llm.get_fallback_llm", lambda: backup)
    fake_llm.agent_replies = [ValueError("a bug, not a busy model")]
    from app.main import app
    with TestClient(app) as client:
        sign_in(client)
        res = client.post("/api/v1/chat", json={"message": "Can I get a refund on my yearly plan?"})
    assert res.status_code == 500 and backup.calls == []


def test_no_backup_without_a_model_name(monkeypatch):
    from app import llm
    llm.get_fallback_llm.cache_clear()
    use(monkeypatch, GROQ_API_KEY="gsk_x", LLM_MODEL="openai/gpt-oss-20b", LLM_FALLBACK_MODEL="openai/gpt-oss-20b")
    assert llm.get_fallback_llm() is None                      # the same model isn't a backup
    llm.get_fallback_llm.cache_clear()
    use(monkeypatch, LLM_FALLBACK_MODEL="openai/gpt-oss-120b")
    assert llm.get_fallback_llm().model_name == "openai/gpt-oss-120b"
    llm.get_fallback_llm.cache_clear()


def test_tests_ignore_every_setting_from_env_files():
    """A new setting must be added to tests/conftest.py APP_SETTINGS, or a developer's .env leaks into tests."""
    import re
    from pathlib import Path
    from tests.conftest import APP_SETTINGS
    root = Path(__file__).resolve().parent.parent
    read = set(re.findall(r'os\.getenv\("([A-Z_]+)"', (root / "app/config.py").read_text()
                          + (root / "app/business/service.py").read_text()))
    assert read <= set(APP_SETTINGS), sorted(read - set(APP_SETTINGS))


# ---------- why didn't an email arrive? ----------

@pytest.fixture
def client():
    from app.main import app
    with TestClient(app) as c:
        yield c


def _status(capsys, email):
    from scripts import email_status
    with patch.object(sys, "argv", ["email_status", email]):
        assert email_status.main() == 0
    return capsys.readouterr().out


def test_email_status_explains_another_business_page_was_used(client, capsys):
    # Neel Threads' owner asks on AcmeCloud's chat page (the default page at /): same answer to the person,
    # nothing sent, and the script says why.
    r = client.post("/api/v1/account/forgot-password", json={"email": "owner@neelthreads.example", "business": "acmecloud"})
    assert r.status_code == 202
    out = _status(capsys, "owner@neelthreads.example")
    assert "Owner of Neel Threads (team account)" in out
    assert "/setup" in out and "Not on another business's chat page" in out
    assert "hasn't tried to send any email" in out and "wrong page or business" in out


def test_team_members_can_reset_on_their_own_business_page(client):
    client.post("/api/v1/account/forgot-password", json={"email": "owner@neelthreads.example", "business": "neel-threads"})
    with session_scope() as s:
        assert s.query(EmailLog).filter_by(to_address="owner@neelthreads.example").count() == 1


def test_email_status_lists_sent_and_failed_emails(client, capsys, monkeypatch):
    client.post("/api/v1/account/forgot-password", json={"email": "sara@example.com", "business": "acmecloud"})
    out = _status(capsys, "sara@example.com")
    assert "Customer of AcmeCloud" in out and "/b/acmecloud" in out
    assert "not sent (console)" in out and "Reset your AcmeCloud password" in out
    # The server still had console settings while .env now says smtp: tell them to restart it.
    monkeypatch.setenv("EMAIL_BACKEND", "smtp")
    monkeypatch.setenv("SMTP_HOST", "127.0.0.1")
    monkeypatch.setenv("SMTP_PORT", "1")
    config.get_settings.cache_clear()
    out = _status(capsys, "sara@example.com")
    assert "only logged, not sent" in out and "start it again" in out
    assert "PROBLEM" in out


def test_email_status_for_an_unknown_address(client, capsys):
    out = _status(capsys, "nobody@nowhere.pk")
    assert "No account uses nobody@nowhere.pk" in out


def test_email_status_shows_the_hourly_limit(client, capsys):
    for _ in range(4):
        client.post("/api/v1/account/forgot-password", json={"email": "sara@example.com", "business": "acmecloud"})
    out = _status(capsys, "sara@example.com")
    assert "3 reset emails in the last hour" in out


def test_server_log_says_why_no_reset_email_was_sent(client, caplog):
    import logging
    with caplog.at_level(logging.INFO, logger="app.auth.accounts"):
        client.post("/api/v1/account/forgot-password", json={"email": "owner@neelthreads.example", "business": "acmecloud"})
    assert "no account at AcmeCloud" in caplog.text and "ow***@neelthreads.example" in caplog.text
    assert "owner@neelthreads.example" not in caplog.text


def test_link_emails_send_an_html_button_through_every_provider(monkeypatch):
    url = "https://help.shop.pk/account#reset=abc"
    mail = Email(to="ali@example.com", subject="Reset", text=f"Hi\n\n{url}\n\nBye", kind="reset_password",
                 sender_name="Neel Threads", action_url=url, action_label="Choose a new password")
    use(monkeypatch, EMAIL_BACKEND="resend", RESEND_API_KEY="re_test", EMAIL_FROM="help@shop.pk")
    post = Recorder()
    monkeypatch.setattr(service.httpx, "post", post)
    service.send(mail)
    assert "Choose a new password</a>" in post.calls[0]["json"]["html"] and post.calls[0]["json"]["text"].endswith("Bye")

    use(monkeypatch, EMAIL_BACKEND="brevo", BREVO_API_KEY="xkeysib-test")
    service.send(mail)
    assert f'href="{url}"' in post.calls[1]["json"]["htmlContent"]

    sent = []

    class FakeSMTP:
        def __init__(self, *a, **k): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def starttls(self, context): pass
        def login(self, *a): pass
        def send_message(self, msg): sent.append(msg)

    monkeypatch.setattr(service.smtplib, "SMTP", FakeSMTP)
    use(monkeypatch, EMAIL_BACKEND="smtp", SMTP_HOST="smtp.example.com")
    service.send(mail)
    msg = sent[0]
    assert msg.is_multipart() and [p.get_content_type() for p in msg.iter_parts()] == ["text/plain", "text/html"]
    assert "Choose a new password" in msg.get_body(("html",)).get_content()
