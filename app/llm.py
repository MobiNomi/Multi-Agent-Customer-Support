"""LLM connection. Built lazily, so importing the app never needs an API key."""
import logging
import math
from functools import lru_cache
from typing import Callable, Optional, Tuple

from langchain_groq import ChatGroq

from app.config import get_settings


class LLMNotConfiguredError(RuntimeError):
    """Raised when a node needs the model but GROQ_API_KEY is missing."""


@lru_cache(maxsize=1)
def get_llm() -> ChatGroq:
    settings = get_settings()
    if not settings.groq_api_key:
        raise LLMNotConfiguredError(
            "GROQ_API_KEY is not set. Copy .env.example to .env and add your Groq key."
        )
    return ChatGroq(
        api_key=settings.groq_api_key,
        model=settings.llm_model,
        temperature=settings.llm_temperature,
        timeout=settings.llm_timeout,
        # With a backup model, don't sit waiting out the main model's rate limit: switch straight away.
        max_retries=0 if _backup_model_name(settings) else settings.llm_max_retries,
    )


def _backup_model_name(settings) -> Optional[str]:
    name = settings.llm_fallback_model
    return name if name and name != settings.llm_model else None


@lru_cache(maxsize=1)
def get_fallback_llm() -> Optional[ChatGroq]:
    """The backup model (LLM_FALLBACK_MODEL), or None. Same provider and key; its own usage limits."""
    settings = get_settings()
    name = _backup_model_name(settings)
    if not name or not settings.groq_api_key:
        return None
    return ChatGroq(api_key=settings.groq_api_key, model=name, temperature=settings.llm_temperature,
                    timeout=settings.llm_timeout, max_retries=settings.llm_max_retries)


logger = logging.getLogger(__name__)


class _WithBackup:
    """Ask the main model; if it's busy or unreachable, ask the backup model the same thing."""

    def __init__(self, main, backup):
        self.main, self.backup = main, backup

    def invoke(self, *args, **kwargs):
        try:
            return self.main.invoke(*args, **kwargs)
        except Exception as exc:
            if model_unavailable(exc) is None:
                raise
            logger.warning("Main AI model unavailable (%s); answering with the backup model", type(exc).__name__)
            return self.backup.invoke(*args, **kwargs)


def with_backup(main, build: Callable):
    """build(model) turns a chat model into what a node needs (tools bound, structured output). Returns that,
    for the main model, falling back to the backup model when one is configured."""
    runnable = build(main)
    backup = get_fallback_llm()
    return _WithBackup(runnable, build(backup)) if backup is not None else runnable


def check_llm() -> str:
    """Round-trip a tiny prompt. Raises on bad key, bad model name or network failure."""
    return get_llm().invoke("Reply with exactly one word: pong").content


BUSY_MESSAGE = ("The assistant is getting a lot of questions right now. Please send your message again in a "
                "minute. Nothing you wrote was lost.")
DOWN_MESSAGE = ("The assistant can't reach its AI service at the moment. Please try again in a minute, or ask "
                "for a person later.")


def model_unavailable(exc: BaseException) -> Optional[Tuple[str, int]]:
    """(message for the customer, seconds to wait) when the AI provider is busy or unreachable, else None.

    Busy = the provider's rate limit (Groq's free tier allows a fixed number of tokens per minute).
    Unreachable = network error, timeout, or an error on the provider's side.
    """
    import groq
    if isinstance(exc, groq.RateLimitError):
        return BUSY_MESSAGE, _retry_after(exc, default=20)
    if isinstance(exc, (groq.APIConnectionError, groq.InternalServerError)):   # includes timeouts
        return DOWN_MESSAGE, 30
    return None


def _retry_after(exc, default: int) -> int:
    try:
        seconds = float(exc.response.headers.get("retry-after"))
    except (AttributeError, TypeError, ValueError):
        return default
    return max(1, min(120, math.ceil(seconds)))
