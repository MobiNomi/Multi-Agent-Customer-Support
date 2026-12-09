"""Postgres-only checks: conversation memory saved in Postgres. Skipped unless TEST_DATABASE_URL is Postgres.

    TEST_DATABASE_URL=postgresql://postgres@127.0.0.1:5432/support_test pytest
"""
import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

from app import config
from app.config import is_postgres, normalize_database_url
from app.memory import count_conversations, open_checkpointer, postgres_conninfo
from tests.conftest import TEST_DATABASE_URL
from tests.helpers import sign_in

pytestmark = pytest.mark.skipif(not (TEST_DATABASE_URL and is_postgres(normalize_database_url(TEST_DATABASE_URL))),
                                reason="needs TEST_DATABASE_URL pointing at Postgres")


def test_url_spellings():
    assert normalize_database_url("postgres://u:p@h:5432/db") == "postgresql+psycopg://u:p@h:5432/db"
    assert normalize_database_url("postgresql://u@h/db") == "postgresql+psycopg://u@h/db"
    assert normalize_database_url("sqlite:///x.db") == "sqlite:///x.db"
    assert postgres_conninfo("postgresql+psycopg://u@h/db") == "postgresql://u@h/db"


def test_conversations_are_saved_in_postgres(monkeypatch, fake_llm):
    monkeypatch.delenv("MEMORY_BACKEND", raising=False)          # Postgres database -> Postgres memory
    config.get_settings.cache_clear()
    assert config.get_settings().memory_backend == "postgres"
    from app.main import app
    with TestClient(app) as client:
        sign_in(client)
        fake_llm.agent_replies = [AIMessage(content="Hello Ali!"), AIMessage(content="You said hello before.")]
        first = client.post("/api/v1/chat", json={"message": "hello"}).json()
        client.post("/api/v1/chat", json={"message": "what did I say?", "session_id": first["session_id"]})
        history = client.get(f"/api/v1/sessions/{first['session_id']}/messages").json()["messages"]
        assert [m["role"] for m in history] == ["customer", "assistant", "customer", "assistant"]
    with open_checkpointer() as saver:
        assert type(saver).__name__ == "PostgresSaver" and count_conversations(saver) >= 1
