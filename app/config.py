"""Central configuration. Every connection setting is read here and nowhere else."""
import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent

# Load .env from the project root no matter where the process was started from.
# Existing environment variables win over .env values.
load_dotenv(PROJECT_ROOT / ".env")

DEFAULT_SQLITE_PATH = PROJECT_ROOT / "data" / "support_system.db"
DEFAULT_MEMORY_PATH = PROJECT_ROOT / "data" / "checkpoints.db"
DEFAULT_KNOWLEDGE_DIR = PROJECT_ROOT / "knowledge"


def _bool(value: str | None, default: bool) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def normalize_database_url(url: str) -> str:
    """Accept the usual Postgres URL spellings and use the psycopg 3 driver this project installs.

    postgres://... and postgresql://... (what Render, Railway, Supabase and Neon hand out) become
    postgresql+psycopg://...; SQLite and URLs that already name a driver are left alone.
    """
    url = (url or "").strip()
    for prefix in ("postgres://", "postgresql://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix):]
    return url


def is_postgres(url: str) -> bool:
    return url.startswith("postgresql")


@dataclass(frozen=True)
class Settings:
    database_url: str
    sql_echo: bool
    seed_demo_data: bool
    memory_backend: str
    memory_db_path: Path
    groq_api_key: str | None
    llm_model: str
    llm_temperature: float
    llm_timeout: float
    llm_max_retries: int
    max_graph_steps: int
    max_tool_rounds: int
    knowledge_dir: Path
    chunk_max_chars: int
    chunk_overlap: int
    retrieval_top_k: int
    demo_mode: bool
    auth_secret: Optional[str]
    access_token_minutes: int
    login_max_attempts: int
    login_lock_minutes: int
    cookie_secure: bool
    registration_enabled: bool
    registrations_per_hour: int
    guardrails_enabled: bool
    chat_messages_per_minute: int
    guest_messages_per_day: int          # per business: what guests (no account) may ask in a day
    guest_starts_per_hour: int           # per network address: new guest chats
    max_tickets_per_hour: int
    action_confirm_minutes: int
    chat_retention_days: int
    business_signup_enabled: bool
    business_signups_per_hour: int
    memory_database_url: Optional[str]
    require_email_verification: bool
    email_backend: str
    smtp_host: Optional[str]
    smtp_port: int
    smtp_username: Optional[str]
    smtp_password: Optional[str]
    smtp_from: str            # the From address for every email (EMAIL_FROM; SMTP_FROM still works)
    smtp_starttls: bool
    public_base_url: Optional[str]
    cors_origins: tuple
    app_env: str              # development or production (production refuses unsafe settings at startup)
    resend_api_key: Optional[str]
    brevo_api_key: Optional[str]
    llm_fallback_model: Optional[str]
    allow_sqlite_in_production: bool

    @property
    def is_production(self) -> bool:
        return self.app_env == "production"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    database_url = normalize_database_url(os.getenv("DATABASE_URL") or f"sqlite:///{DEFAULT_SQLITE_PATH}")
    # With Postgres, conversations are saved in Postgres too unless MEMORY_BACKEND says otherwise.
    memory_backend = (os.getenv("MEMORY_BACKEND") or ("postgres" if is_postgres(database_url) else "sqlite"))
    return Settings(
        database_url=database_url,
        sql_echo=_bool(os.getenv("SQL_ECHO"), False),
        seed_demo_data=_bool(os.getenv("SEED_DEMO_DATA"), True),
        memory_backend=memory_backend.strip().lower(),
        memory_db_path=Path(os.getenv("MEMORY_DB_PATH") or DEFAULT_MEMORY_PATH),
        groq_api_key=os.getenv("GROQ_API_KEY") or None,
        llm_model=os.getenv("LLM_MODEL", "openai/gpt-oss-20b"),
        llm_temperature=float(os.getenv("LLM_TEMPERATURE", "0.0")),
        llm_timeout=float(os.getenv("LLM_TIMEOUT", "30")),
        llm_max_retries=int(os.getenv("LLM_MAX_RETRIES", "2")),
        max_graph_steps=int(os.getenv("MAX_GRAPH_STEPS", "20")),
        max_tool_rounds=int(os.getenv("MAX_TOOL_ROUNDS", "4")),
        knowledge_dir=Path(os.getenv("KNOWLEDGE_DIR") or DEFAULT_KNOWLEDGE_DIR),
        chunk_max_chars=int(os.getenv("CHUNK_MAX_CHARS", "1200")),
        chunk_overlap=int(os.getenv("CHUNK_OVERLAP", "150")),
        retrieval_top_k=int(os.getenv("RETRIEVAL_TOP_K", "4")),
        demo_mode=_bool(os.getenv("DEMO_MODE"), True),
        auth_secret=os.getenv("AUTH_SECRET") or None,
        access_token_minutes=int(os.getenv("ACCESS_TOKEN_MINUTES", "480")),
        login_max_attempts=int(os.getenv("LOGIN_MAX_ATTEMPTS", "5")),
        login_lock_minutes=int(os.getenv("LOGIN_LOCK_MINUTES", "15")),
        cookie_secure=_bool(os.getenv("COOKIE_SECURE"), False),
        registration_enabled=_bool(os.getenv("REGISTRATION_ENABLED"), True),
        registrations_per_hour=int(os.getenv("REGISTRATIONS_PER_HOUR", "5")),
        guardrails_enabled=_bool(os.getenv("GUARDRAILS_ENABLED"), True),
        chat_messages_per_minute=int(os.getenv("CHAT_MESSAGES_PER_MINUTE", "10")),
        guest_messages_per_day=int(os.getenv("GUEST_MESSAGES_PER_DAY", "500")),
        guest_starts_per_hour=int(os.getenv("GUEST_STARTS_PER_HOUR", "20")),
        max_tickets_per_hour=int(os.getenv("MAX_TICKETS_PER_HOUR", "3")),
        action_confirm_minutes=int(os.getenv("ACTION_CONFIRM_MINUTES", "30")),
        chat_retention_days=max(0, int(os.getenv("CHAT_RETENTION_DAYS", "180"))),
        business_signup_enabled=_bool(os.getenv("BUSINESS_SIGNUP_ENABLED"), True),
        business_signups_per_hour=int(os.getenv("BUSINESS_SIGNUPS_PER_HOUR", "3")),
        memory_database_url=os.getenv("MEMORY_DATABASE_URL") or None,
        require_email_verification=_bool(os.getenv("REQUIRE_EMAIL_VERIFICATION"), True),
        email_backend=(os.getenv("EMAIL_BACKEND") or "console").strip().lower(),
        smtp_host=os.getenv("SMTP_HOST") or None,
        smtp_port=int(os.getenv("SMTP_PORT", "587")),
        smtp_username=os.getenv("SMTP_USERNAME") or None,
        smtp_password=os.getenv("SMTP_PASSWORD") or None,
        smtp_from=_email_from(),
        smtp_starttls=_bool(os.getenv("SMTP_STARTTLS"), True),
        public_base_url=(os.getenv("PUBLIC_BASE_URL") or "").rstrip("/") or None,
        cors_origins=tuple(o.strip() for o in os.getenv("CORS_ORIGINS", "").split(",") if o.strip()),
        app_env=(os.getenv("APP_ENV") or "development").strip().lower(),
        resend_api_key=os.getenv("RESEND_API_KEY") or None,
        brevo_api_key=os.getenv("BREVO_API_KEY") or None,
        llm_fallback_model=(os.getenv("LLM_FALLBACK_MODEL") or "").strip() or None,
        allow_sqlite_in_production=_bool(os.getenv("ALLOW_SQLITE_IN_PRODUCTION"), False),
    )


def _email_from() -> str:
    """EMAIL_FROM, else SMTP_FROM, else the SMTP username when it's an address (Gmail sends only "from" the
    account you sign in with), else a placeholder that production mode rejects."""
    for value in (os.getenv("EMAIL_FROM"), os.getenv("SMTP_FROM")):
        if value and value.strip():
            return value.strip()
    username = (os.getenv("SMTP_USERNAME") or "").strip()
    return username if "@" in username else "no-reply@example.com"
