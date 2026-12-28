"""Is this configuration safe to run for real customers?

With APP_ENV=production the app refuses to start while any required check fails, and says how to fix it.
See the list any time, in any mode, with: python -m scripts.check_production
"""
from dataclasses import dataclass
from typing import List

from app.config import Settings

MIN_SECRET_LENGTH = 32


@dataclass(frozen=True)
class Check:
    ok: bool
    label: str        # what's being checked, in plain words
    fix: str          # what to change when it fails
    required: bool = True


def checks(s: Settings) -> List[Check]:
    real_email = s.email_backend in ("smtp", "resend", "brevo")
    email_ready = (
        (s.email_backend == "smtp" and bool(s.smtp_host and s.smtp_username and s.smtp_password))
        or (s.email_backend == "resend" and bool(s.resend_api_key))
        or (s.email_backend == "brevo" and bool(s.brevo_api_key))
    )
    return [
        Check(bool(s.auth_secret) and len(s.auth_secret) >= MIN_SECRET_LENGTH,
              "AUTH_SECRET is a long random secret",
              "Set AUTH_SECRET to the output of: python -c \"import secrets; print(secrets.token_urlsafe(48))\". "
              "Without it everyone is signed out on every restart, and sessions could be forged if it's weak."),
        Check(not s.demo_mode, "Demo mode is off",
              "Set DEMO_MODE=false. Demo mode lists accounts and their password on the sign-in pages and opens "
              "the test outbox."),
        Check(not s.seed_demo_data, "Demo data isn't loaded",
              "Set SEED_DEMO_DATA=false, or an empty database gets the demo businesses and their known password."),
        Check(s.cookie_secure, "Sign-in cookies are sent over HTTPS only", "Set COOKIE_SECURE=true."),
        Check(bool(s.public_base_url and s.public_base_url.startswith("https://")),
              "PUBLIC_BASE_URL is your site's https:// address",
              "Set PUBLIC_BASE_URL=https://your-domain (used in every emailed link)."),
        Check(real_email and email_ready, "Emails are really sent (password resets, confirmations, invites)",
              "Set EMAIL_BACKEND to resend, brevo or smtp, with its key or SMTP settings. "
              "Test it with: python -m scripts.send_test_email you@example.com"),
        Check("@example.com" not in s.smtp_from and "@" in s.smtp_from, "EMAIL_FROM is a real sender address",
              "Set EMAIL_FROM, e.g. Support <no-reply@yourdomain.com>, on a domain you verified with your email "
              "provider."),
        Check(bool(s.groq_api_key), "The AI key is set", "Set GROQ_API_KEY."),
        Check(not s.database_url.startswith("sqlite") or s.allow_sqlite_in_production,
              "The database is Postgres",
              "Set DATABASE_URL to a Postgres database. Most hosts wipe local files on every deploy, which would "
              "delete a SQLite database. (On a server with a permanent disk, ALLOW_SQLITE_IN_PRODUCTION=true.)"),
        Check("*" not in s.cors_origins, "No website can call the API with customers' cookies",
              "Remove * from CORS_ORIGINS; list only your own sites."),
        Check(s.guardrails_enabled, "Guardrails are on", "Set GUARDRAILS_ENABLED=true."),
        Check(s.require_email_verification, "New businesses must confirm their email",
              "Set REQUIRE_EMAIL_VERIFICATION=true, or anyone can open a help page with a fake address.",
              required=False),
        Check(bool(s.llm_fallback_model), "A backup AI model is set for busy times",
              "Set LLM_FALLBACK_MODEL (for example openai/gpt-oss-120b), so customers still get answers when "
              "the main model's limit is reached.", required=False),
        Check(s.chat_retention_days > 0, "Old chats are deleted automatically",
              "Set CHAT_RETENTION_DAYS (for example 180) so chats aren't kept forever. Keeping personal data "
              "only as long as needed is part of most privacy laws.", required=False),
    ]


def blocking_problems(s: Settings) -> List[Check]:
    return [c for c in checks(s) if c.required and not c.ok]


class UnsafeProductionSettings(RuntimeError):
    pass


def enforce(s: Settings) -> None:
    """In production, refuse to start with unsafe settings. Raises UnsafeProductionSettings."""
    if not s.is_production:
        return
    problems = blocking_problems(s)
    if problems:
        lines = "\n".join(f"  - {c.label}: {c.fix}" for c in problems)
        raise UnsafeProductionSettings(f"APP_ENV=production, but {len(problems)} setting(s) aren't safe yet:\n{lines}\n"
                                       "Fix them in your environment, or run python -m scripts.check_production.")
