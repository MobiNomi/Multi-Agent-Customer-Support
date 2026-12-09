"""Conversation memory: where LangGraph saves each chat's state between messages.

- sqlite (default with SQLite): saved to data/checkpoints.db, survives restarts.
- postgres (default when DATABASE_URL is Postgres): saved in Postgres (MEMORY_DATABASE_URL, else
  DATABASE_URL), so several app servers can share conversations.
- memory: kept in RAM, wiped on restart (handy for quick experiments).
"""
import sqlite3
from contextlib import contextmanager
from typing import Iterator

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.sqlite import SqliteSaver

from app.config import get_settings, is_postgres, normalize_database_url

BACKENDS = ("sqlite", "postgres", "memory")


def postgres_conninfo(url: str) -> str:
    """psycopg wants a plain postgresql:// URL, without SQLAlchemy's +driver part."""
    url = normalize_database_url(url)
    return "postgresql://" + url.split("://", 1)[1]


@contextmanager
def open_checkpointer() -> Iterator[BaseCheckpointSaver]:
    """Open the configured checkpointer for the lifetime of the app, then close it."""
    settings = get_settings()
    backend = settings.memory_backend

    if backend == "memory":
        yield InMemorySaver()
        return
    if backend == "postgres":
        yield from _postgres(settings)
        return
    if backend != "sqlite":
        raise ValueError(f"MEMORY_BACKEND must be one of {BACKENDS}, got {backend!r}")

    path = settings.memory_db_path
    path.parent.mkdir(parents=True, exist_ok=True)
    # One shared connection: SqliteSaver serialises access with its own lock,
    # so it is safe across FastAPI's worker threads.
    conn = sqlite3.connect(str(path), check_same_thread=False)
    try:
        saver = SqliteSaver(conn)
        saver.setup()  # creates tables if missing, enables WAL
        yield saver
    finally:
        conn.close()


def _postgres(settings):
    from langgraph.checkpoint.postgres import PostgresSaver
    from psycopg.rows import dict_row
    from psycopg_pool import ConnectionPool

    url = settings.memory_database_url or settings.database_url
    if not is_postgres(normalize_database_url(url)):
        raise ValueError("MEMORY_BACKEND=postgres needs a Postgres MEMORY_DATABASE_URL or DATABASE_URL.")
    # A small pool shared by FastAPI's worker threads. autocommit and dict rows are what PostgresSaver expects.
    pool = ConnectionPool(postgres_conninfo(url), min_size=1, max_size=10, open=True,
                          kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row})
    try:
        saver = PostgresSaver(pool)
        saver.setup()  # creates its tables if missing
        yield saver
    finally:
        pool.close()


def count_conversations(saver: BaseCheckpointSaver) -> int:
    """Number of saved conversations (threads). Works for every backend."""
    if isinstance(saver, SqliteSaver):
        with saver.lock:
            row = saver.conn.execute("SELECT COUNT(DISTINCT thread_id) FROM checkpoints").fetchone()
        return int(row[0])
    if type(saver).__name__ == "PostgresSaver":
        with saver._cursor() as cur:
            cur.execute("SELECT COUNT(DISTINCT thread_id) AS n FROM checkpoints")
            return int(cur.fetchone()["n"])
    return len({c.config["configurable"]["thread_id"] for c in saver.list(None)})
