import os

import pytest

from app import config
from app.database import connection
from app.database.seed import seed_database
from app.llm import get_fallback_llm, get_llm
from app.rag.knowledge_base import get_knowledge_base
from tests.fakes import FakeLLM


# Run the whole suite on Postgres instead of SQLite:
#   TEST_DATABASE_URL=postgresql://postgres@127.0.0.1:5432/support_test pytest
# Every test drops and re-creates the tables in that database, so never point it at real data.
TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")


# Every setting the app reads. app/config.py loads .env into the environment, so a developer's real
# settings (an SMTP password, APP_ENV=production, a backup model) would otherwise leak into the tests.
APP_SETTINGS = (
    "ACCESS_TOKEN_MINUTES", "ACTION_CONFIRM_MINUTES", "ALLOW_SQLITE_IN_PRODUCTION", "APP_ENV", "AUTH_SECRET",
    "BREVO_API_KEY", "BUSINESS_SIGNUPS_PER_HOUR", "CHAT_RETENTION_DAYS", "BUSINESS_SIGNUP_ENABLED", "CHAT_MESSAGES_PER_MINUTE",
    "GUEST_MESSAGES_PER_DAY", "GUEST_STARTS_PER_HOUR",
    "CHUNK_MAX_CHARS", "CHUNK_OVERLAP", "COOKIE_SECURE", "CORS_ORIGINS", "DATABASE_URL", "DEFAULT_BUSINESS",
    "DEMO_MODE", "EMAIL_BACKEND", "EMAIL_FROM", "GROQ_API_KEY", "GUARDRAILS_ENABLED", "KNOWLEDGE_DIR",
    "LLM_FALLBACK_MODEL", "LLM_MAX_RETRIES", "LLM_MODEL", "LLM_TEMPERATURE", "LLM_TIMEOUT",
    "LOGIN_LOCK_MINUTES", "LOGIN_MAX_ATTEMPTS", "MAX_GRAPH_STEPS", "MAX_TICKETS_PER_HOUR", "MAX_TOOL_ROUNDS",
    "MEMORY_BACKEND", "MEMORY_DATABASE_URL", "MEMORY_DB_PATH", "PUBLIC_BASE_URL", "REGISTRATIONS_PER_HOUR",
    "REGISTRATION_ENABLED", "REQUIRE_EMAIL_VERIFICATION", "RESEND_API_KEY", "RETRIEVAL_TOP_K",
    "SEED_DEMO_DATA", "SMTP_FROM", "SMTP_HOST", "SMTP_PASSWORD", "SMTP_PORT", "SMTP_STARTTLS",
    "SMTP_USERNAME", "SQL_ECHO",
)


@pytest.fixture(autouse=True)
def isolated_db(tmp_path, monkeypatch):
    """Every test gets its own freshly seeded database (a new SQLite file by default), default settings
    whatever is in .env, and no real API key."""
    for name in APP_SETTINGS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DATABASE_URL", TEST_DATABASE_URL or f"sqlite:///{tmp_path / 'test.db'}")
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.setenv("AUTH_SECRET", "test-secret-" + "x" * 40)
    monkeypatch.setenv("DEMO_MODE", "true")
    monkeypatch.setenv("SEED_DEMO_DATA", "false")
    monkeypatch.setenv("MEMORY_BACKEND", "sqlite")
    monkeypatch.setenv("MEMORY_DB_PATH", str(tmp_path / "checkpoints.db"))
    config.get_settings.cache_clear()
    get_llm.cache_clear()
    get_fallback_llm.cache_clear()
    get_knowledge_base.cache_clear()
    connection.reset_engine()
    seed_database()
    yield
    connection.reset_engine()
    config.get_settings.cache_clear()
    get_llm.cache_clear()
    get_fallback_llm.cache_clear()


@pytest.fixture
def fake_llm(monkeypatch):
    """Patch the model into the router and the agents. Script replies via fake_llm.agent_replies."""
    fake = FakeLLM()
    monkeypatch.setattr("app.graph.agents.get_llm", lambda: fake)
    monkeypatch.setattr("app.graph.router.get_llm", lambda: fake)
    return fake
