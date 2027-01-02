import asyncio
import html
import logging
import re
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional

from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.concurrency import run_in_threadpool
from fastapi.staticfiles import StaticFiles
from langchain_core.messages import HumanMessage
from langgraph.errors import GraphRecursionError
from pydantic import BaseModel, Field

from app import privacy
from app.actions.service import ActionError, actions_by_ids
from app.actions.updates import as_message, missing_updates
from app.api import account as account_api
from app.api import actions as actions_api
from app.api import setup as setup_api
from app.api import staff as staff_api
from app.api.conversation import thread_id_for, thread_messages, with_actions
from app.api.schemas import ActionOut
from app.auth import visitors
from app.auth.dependencies import COOKIE_NAME, get_current_visitor
from app.auth.ratelimit import SlidingWindowLimiter
from app.auth.service import (AccountLocked, AuthUser, EmailTaken, LoginFailed, authenticate,
                              register_customer, validate_registration)
from app.auth.session import start_session
from app.business import insights, knowledge
from app.business.service import BusinessNotFound, business_count, default_business, resolve
from app.email.service import send as send_email
from app.config import get_settings
from app.database.connection import check_db, init_db, session_scope
from app.database.models import Customer
from app.database.seed import (DEMO_ACCOUNTS, DEMO_PASSWORD, DEMO_STAFF, DEMO_TEAM, ensure_demo_passwords,
                               ensure_demo_payments, ensure_demo_staff, ensure_demo_store, ensure_demo_words,
                               seed_if_empty)
from app.graph.history import (current_turn_action_ids, current_turn_reply, current_turn_reply_id, current_turn_retrieved,
                               current_turn_sources, current_turn_tool_calls)
from app.graph.workflow import build_support_graph
from app.guardrails.notes import notes as guardrail_notes
from app.guardrails.notes import record as record_guardrails
from app.guardrails.sensitive import mask_sensitive
from app.llm import LLMNotConfiguredError, model_unavailable
from app.memory import open_checkpointer
from app.production import enforce as enforce_production

logging.basicConfig(level=logging.INFO, format="%(levelname)s:     %(name)s - %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)   # don't log every Groq HTTP call
logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).resolve().parent / "static"


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    enforce_production(settings)          # APP_ENV=production: refuse to start with unsafe settings
    init_db()
    if settings.email_backend == "console":
        logger.warning("Emails are NOT being sent (EMAIL_BACKEND=console). Read them at /dev/outbox, or set up "
                       "real sending: python -m scripts.send_test_email you@example.com explains how.")
    if settings.seed_demo_data and seed_if_empty():
        logger.info("Empty database: loaded demo data")
    if settings.demo_mode and ensure_demo_passwords():
        logger.info("Demo accounts can now sign in with the demo password")
    if settings.demo_mode and ensure_demo_staff():
        logger.info("Demo owner account ready: %s", DEMO_STAFF["email"])
    if settings.demo_mode and ensure_demo_payments():
        logger.info("Added new demo payments (Sara's duplicate charge on ORD-1035)")
    if settings.demo_mode and ensure_demo_store():
        logger.info("Added the second demo business, Neel Threads: chat at /b/neel-threads")
    if settings.demo_mode and ensure_demo_words():
        logger.info("Added example word rules to Neel Threads (setup panel > Customer words)")
    for name in knowledge.import_pending_folders():
        logger.info("Imported the documents in %s into %s", settings.knowledge_dir, name)
    if not settings.auth_secret:
        logger.warning("AUTH_SECRET is not set: everyone is signed out whenever the server restarts. "
                       "Set AUTH_SECRET in .env.")
    default = default_business()
    if default:   # build the default business's search index now, so the first chat isn't slow
        kb = knowledge.knowledge_for(default.id)
        logger.info("%d business(es). Default: %s, %d documents, %d chunks", business_count(), default.name,
                    len(kb.doc_ids), len(kb.chunks))
    else:
        logger.warning("No business yet. Create one at http://127.0.0.1:8000/setup")
    app.state.registration_limiter = SlidingWindowLimiter(settings.registrations_per_hour, 3600)
    app.state.business_signup_limiter = SlidingWindowLimiter(settings.business_signups_per_hour, 3600)
    app.state.reset_limiter = SlidingWindowLimiter(10, 3600)   # "forgot password" requests per IP per hour
    app.state.chat_limiter = SlidingWindowLimiter(settings.chat_messages_per_minute, 60)
    app.state.extract_limiter = SlidingWindowLimiter(40, 600)   # file uploads read per business per 10 minutes
    app.state.import_limiter = SlidingWindowLimiter(60, 600)    # order files checked or imported per business
    app.state.summary_email_limiter = SlidingWindowLimiter(3, 3600)  # "email me this summary" per owner per hour
    # Visitors without a password (app/auth/visitors.py), per network address unless said otherwise.
    app.state.guest_start_limiter = SlidingWindowLimiter(settings.guest_starts_per_hour, 3600)
    app.state.guest_chat_limiter = SlidingWindowLimiter(40, 600)               # guest messages per 10 minutes
    app.state.guest_daily_limiter = SlidingWindowLimiter(settings.guest_messages_per_day, 86400)  # per business
    app.state.code_limiter = SlidingWindowLimiter(10, 3600)                    # "email me a code" per hour
    app.state.code_verify_limiter = SlidingWindowLimiter(30, 3600)             # code tries per hour
    # Checkpointer = per-session conversation memory (SQLite by default, survives restarts).
    with open_checkpointer() as checkpointer:
        app.state.graph = build_support_graph(checkpointer=checkpointer)
        try:
            found = privacy.backfill(checkpointer)
            if found:
                logger.info("Found %d earlier chat(s) in the conversation memory", found)
            privacy.cleanup(checkpointer)             # then once a day, below
        except Exception:
            logger.exception("Clean-up of old chats failed")
        cleaner = asyncio.create_task(_background_jobs(checkpointer))
        logger.info("Chat page: http://127.0.0.1:8000  |  Staff console: http://127.0.0.1:8000/staff  |  "
                    "Setup panel: http://127.0.0.1:8000/setup  |  API docs: http://127.0.0.1:8000/docs")
        try:
            yield
        finally:
            cleaner.cancel()


async def _background_jobs(checkpointer) -> None:
    """While the app runs: weekly summary emails (checked every hour, starting a minute after start-up, so a
    server restarted every day still sends them) and the daily clean-up of chats older than
    CHAT_RETENTION_DAYS (and other old records)."""
    base_url = get_settings().public_base_url or "http://127.0.0.1:8000"
    last_cleanup = time.monotonic()
    await asyncio.sleep(60)
    while True:
        try:
            await run_in_threadpool(insights.send_weekly_reports, base_url)
        except Exception:
            logger.exception("Weekly summary emails failed")
        if time.monotonic() - last_cleanup >= 24 * 3600:
            last_cleanup = time.monotonic()
            try:
                await run_in_threadpool(privacy.cleanup, checkpointer)
            except Exception:
                logger.exception("Clean-up of old chats failed")
        await asyncio.sleep(3600)


app = FastAPI(
    title="Multi-Agent Customer Support System",
    description="Customer support API powered by LangGraph and Groq.",
    version="2.8.0",
    lifespan=lifespan,
)

if get_settings().cors_origins:  # only needed when the chat UI is hosted on another domain
    app.add_middleware(CORSMiddleware, allow_origins=list(get_settings().cors_origins),
                       allow_methods=["GET", "POST"], allow_headers=["*"])

@app.middleware("http")
async def security_headers(request: Request, call_next):
    """Standard browser protections on every response (pages can still set their own, stricter ones)."""
    response = await call_next(request)
    headers = response.headers
    headers.setdefault("X-Content-Type-Options", "nosniff")            # don't guess file types
    headers.setdefault("X-Frame-Options", "DENY")                      # no framing by other sites (clickjacking)
    headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    if get_settings().is_production:                                   # browsers: always use HTTPS for this site
        headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    return response


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
app.include_router(actions_api.router)
app.include_router(staff_api.router)
app.include_router(setup_api.router)
app.include_router(account_api.router)


@app.exception_handler(ActionError)
def action_error(request: Request, exc: ActionError):
    """Refused or impossible steps on a request (not found, already decided, expired, missing reason)."""
    return JSONResponse({"detail": exc.message}, status_code=exc.status_code)


@app.exception_handler(BusinessNotFound)
def business_not_found(request: Request, exc: BusinessNotFound):
    return JSONResponse({"detail": str(exc)}, status_code=404)


# ---------- models ----------

class ChatRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=4000,
                         examples=["I was charged twice on my card for order ORD-1034."])
    session_id: Optional[str] = Field(
        default=None, max_length=100,
        description="Send back the session_id from the previous reply to continue the same conversation.",
    )


class ToolUse(BaseModel):
    name: str
    args: Dict[str, Any]
    refused: bool = Field(default=False, description="Not run: guests can't use account tools.")


class GuardrailNote(BaseModel):
    stage: str = Field(description="input, router, action or output")
    kind: str
    message: str


class ChatResponse(BaseModel):
    response: str
    session_id: str
    assigned_agent: Optional[str]
    intent: Optional[str]
    confidence: Optional[float]
    needs_human: bool
    ticket_id: Optional[str]
    sources: List[str] = Field(default_factory=list,
                               description="Document sections the reply cites.")
    retrieved: List[str] = Field(default_factory=list,
                                 description="Every document section the agent looked up for this reply.")
    tools_used: List[ToolUse] = Field(default_factory=list,
                                      description="Tools the agent called for this answer, in order.")
    guardrails: List[GuardrailNote] = Field(default_factory=list,
                                            description="Safety checks that changed or stopped something.")
    message_masked: Optional[str] = Field(default=None,
                                          description="Your message as it was sent and saved, if sensitive "
                                                      "details were hidden.")
    actions: List[ActionOut] = Field(default_factory=list,
                                     description="Changes this reply proposed. Each needs the customer's "
                                                 "confirmation: POST /api/v1/actions/{id}/confirm.")
    needs_verification: bool = Field(default=False, description="A guest asked about their own order or account: "
                                                                  "offer sign-in with the order number.")
    turn_id: Optional[int] = Field(default=None, description="Present when the reply can be rated (an answer, not "
                                                             "small talk or a refusal): POST /api/v1/feedback.")


class HistoryMessage(BaseModel):
    role: Literal["customer", "assistant", "support"]
    content: str
    actions: Optional[List[ActionOut]] = Field(default=None, description="Requests this reply proposed.")
    update_id: Optional[int] = None
    kind: Optional[str] = None
    author: Optional[str] = Field(default=None, description="For support messages: the staff member's name.")
    created_at: Optional[str] = None
    turn_id: Optional[int] = Field(default=None, description="For assistant replies that can be rated.")
    rating: Optional[int] = Field(default=None, description="The customer's rating: 1 helpful, -1 not helpful.")


class FeedbackRequest(BaseModel):
    turn_id: int
    rating: Literal[1, -1, 0] = Field(description="1 helpful, -1 not helpful, 0 take the rating back.")
    comment: Optional[str] = Field(default=None, max_length=1000, description="What went wrong (thumbs down only).")


class FeedbackResponse(BaseModel):
    turn_id: int
    rating: Optional[int]


class SessionHistory(BaseModel):
    session_id: str
    messages: List[HistoryMessage]
    last_update_id: int = Field(0, description="Poll /sessions/{id}/updates?after=<this> for newer support messages.")


BUSINESS_FIELD = Field(default=None, max_length=60, examples=["acmecloud"],
                       description="The business's link name (from /b/<slug>). Empty = the default business.")


class LoginRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=254, examples=["ali@example.com"])
    password: str = Field(..., min_length=1, max_length=256, examples=["demo1234"])
    business: Optional[str] = BUSINESS_FIELD


class RegisterRequest(BaseModel):
    name: str = Field(..., max_length=200, examples=["Ayesha Malik"])
    email: str = Field(..., max_length=254, examples=["ayesha@example.com"])
    password: str = Field(..., max_length=256, examples=["a-long-password"])
    business: Optional[str] = BUSINESS_FIELD


class AuthOptions(BaseModel):
    registration_enabled: bool
    business_signup_enabled: bool = False
    chat_retention_days: int = Field(0, description="Chats are deleted this many days after their last "
                                                    "message; 0 = kept.")


class BusinessBrief(BaseModel):
    slug: str
    name: str
    bot_name: str
    currency: str


class PublicBusiness(BusinessBrief):
    """What the chat page shows before anyone signs in."""
    greeting: str
    chat_path: str
    open: bool = Field(True, description="False until the owner confirms their email: customers can't sign in yet.")
    guest_chat: bool = Field(True, description="Visitors can ask questions without signing in.")
    code_sign_in: bool = Field(True, description="Customers can sign in with an order number and an emailed code.")


class Account(BaseModel):
    id: str
    name: str
    email: str = Field(description="Empty for guests.")
    plan: str
    orders: List[str]
    business: Optional[BusinessBrief] = None
    role: Literal["customer", "guest"] = Field("customer", description="guest: chatting without an account.")


class GuestRequest(BaseModel):
    business: Optional[str] = Field(None, max_length=60, description="The business's link name; empty for the default.")


class CodeRequest(BaseModel):
    business: Optional[str] = Field(None, max_length=60)
    order_id: str = Field(..., max_length=60, examples=["ORD-2001"])
    email: str = Field(..., max_length=254)


class CodeStarted(BaseModel):
    challenge: str = Field(description="Send it back with the code to POST /api/v1/auth/code/verify.")
    note: str


class CodeVerify(BaseModel):
    business: Optional[str] = Field(None, max_length=60)
    challenge: str = Field(..., max_length=100)
    code: str = Field(..., max_length=20)


class LoginResponse(BaseModel):
    customer: Account
    access_token: str = Field(description="Also set as an HttpOnly cookie. API clients can send it as "
                                          "'Authorization: Bearer <token>'.")
    token_type: str = "bearer"
    expires_at: datetime


class DemoAccount(BaseModel):
    name: str
    email: str
    plan: str
    password: str
    role: str = "customer"
    business_slug: Optional[str] = None
    business_name: Optional[str] = None


def _brief(profile) -> BusinessBrief:
    return BusinessBrief(slug=profile.slug, name=profile.name, bot_name=profile.bot_name, currency=profile.currency)


def _account(user: AuthUser) -> Account:
    from app.business.service import get_profile
    profile = get_profile(user.business_id)
    return Account(id=user.id, name=user.name, email="" if user.is_guest else user.email, plan=user.plan,
                   orders=user.orders, business=_brief(profile) if profile else None,
                   role="guest" if user.is_guest else "customer")


# ---------- pages ----------

def _chat_page(profile, status_code: int = 200) -> HTMLResponse:
    """The chat page with the business's name filled in (the script reads the rest from the API)."""
    page = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    name = html.escape(profile.name) if profile else "Customer"
    return HTMLResponse(page.replace("{{BUSINESS_NAME}}", name), status_code=status_code)


@app.get("/", include_in_schema=False)
def chat_page():
    return _chat_page(default_business())


@app.get("/b/{slug}", include_in_schema=False)
def business_chat_page(slug: str):
    """The same chat page for any business. Unknown link: the page says so (status 404)."""
    from app.business.service import get_by_slug
    profile = get_by_slug(slug)
    return _chat_page(profile, 200 if profile else 404)


@app.get("/staff", include_in_schema=False)
def staff_console_page():
    return FileResponse(STATIC_DIR / "staff.html")


@app.get("/setup", include_in_schema=False)
def setup_page():
    return FileResponse(STATIC_DIR / "setup.html")


@app.get("/account", include_in_schema=False)
def account_page():
    """Forgot password, reset password, confirm email, accept an invite, change password."""
    return FileResponse(STATIC_DIR / "account.html", headers={"Referrer-Policy": "no-referrer",
                                                              "Cache-Control": "no-store"})


def _outbox_enabled() -> bool:
    """Demo mode only. With a real email backend it shows just the emails to test addresses (demo accounts)."""
    return get_settings().demo_mode


@app.get("/api/v1/dev/outbox", include_in_schema=False)
def outbox_json():
    """Emails the console backend recorded instead of sending (demo mode only)."""
    if not _outbox_enabled():
        raise HTTPException(status_code=404, detail="Not found")
    from app.email.service import outbox
    return outbox()


@app.get("/dev/outbox", include_in_schema=False)
def outbox_page():
    """A test inbox for local use: every email the app would have sent, with clickable links."""
    if not _outbox_enabled():
        raise HTTPException(status_code=404, detail="Not found")
    from app.email.service import outbox
    items = []
    for m in outbox():
        body = html.escape(m["body"] or "(text not kept)")
        body = re.sub(r"(https?://[^\s<]+)", r'<a href="\1">\1</a>', body)
        items.append(f'<article><p class="meta">{html.escape(m["created_at"] or "")} &middot; to '
                     f'<strong>{html.escape(m["to"])}</strong></p><h2>{html.escape(m["subject"])}</h2>'
                     f'<pre>{body}</pre></article>')
    page = ("<!doctype html><html lang=en><head><meta charset=utf-8><meta name=viewport content='width=device-width'>"
            "<title>Test outbox</title><meta http-equiv=refresh content=15><link rel=stylesheet href='/static/styles.css'>"
            "<style>main{max-width:760px;margin:0 auto;padding:28px 20px;overflow:auto}article{background:#fff;"
            "border:1px solid var(--line);border-radius:10px;padding:14px 18px;margin:0 0 12px}h1{margin:0 0 4px}"
            "h2{font-size:16px;margin:4px 0 8px}.meta{margin:0;color:var(--muted);font-size:13px}pre{white-space:"
            "pre-wrap;font:14px/1.55 var(--sans);margin:0}</style></head><body><main><h1>Test outbox</h1>"
            "<p class=meta>Emails the app would have sent (EMAIL_BACKEND=console). Newest first; refreshes every "
            "15 seconds. Set EMAIL_BACKEND=smtp to send real emails.</p><br>"
            + ("".join(items) or "<p>No emails yet.</p>") + "</main></body></html>")
    return HTMLResponse(page, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


# ---------- API ----------

@app.get("/health")
def health_check():
    settings = get_settings()
    db_ok = check_db()
    try:
        default = default_business()
        kb = knowledge.knowledge_for(default.id) if default else None
        docs = f"{len(kb.doc_ids)} documents, {len(kb.chunks)} chunks (default business)" if kb else "no business yet"
        businesses = business_count()
    except Exception:
        docs, businesses = "unavailable", 0
    body = {
        "status": "ok" if db_ok else "error",
        "service": "multi-agent-support-api",
        "database": "ok" if db_ok else "unreachable",
        "llm": "configured" if settings.groq_api_key else "missing GROQ_API_KEY",
        "model": settings.llm_model,
        "memory": settings.memory_backend,
        "businesses": businesses,
        "knowledge": docs,
    }
    return JSONResponse(body, status_code=200 if db_ok else 503)


def _thread_config(customer_id: str, session_id: str) -> dict:
    return {"configurable": {"thread_id": thread_id_for(customer_id, session_id)},
            "recursion_limit": get_settings().max_graph_steps}


# Plain `def`: FastAPI runs it in a worker thread, so the blocking graph call
# doesn't freeze the event loop for other requests.
@app.post("/api/v1/chat", response_model=ChatResponse)
def chat_endpoint(request: ChatRequest, http: Request, user: AuthUser = Depends(get_current_visitor)):
    # The customer comes from the signed-in session, never from the request body.
    customer_id = user.id
    if user.is_guest:
        _guest_checks(user, http)
    session_id = request.session_id or uuid.uuid4().hex
    settings = get_settings()

    message, masked_kinds = request.message, []
    started = time.monotonic()
    if settings.guardrails_enabled:
        allowed, retry_after = app.state.chat_limiter.hit(customer_id)
        if not allowed:
            raise HTTPException(status_code=429,
                                detail=f"You're sending messages too quickly. Wait {retry_after} seconds and try again.",
                                headers={"Retry-After": str(retry_after)})
        # Hide card numbers, passwords etc. before the message is sent to the model or saved anywhere.
        message, masked_kinds = mask_sensitive(request.message)
        record_guardrails(masked_kinds, customer_id, f"{customer_id}:{session_id}")

    # Staff decisions and account updates since the last message go into the conversation memory first,
    # so the assistant knows that, say, the refund was approved.
    config = _thread_config(customer_id, session_id)
    try:
        privacy.touch(config["configurable"]["thread_id"], customer_id, user.business_id)
    except Exception:
        logger.exception("Could not record the chat (session %s)", session_id)
    try:
        current = app.state.graph.get_state(config).values.get("messages", [])
        updates = [as_message(u) for u in missing_updates(config["configurable"]["thread_id"], current)]
    except Exception:
        logger.exception("Could not load support updates (session %s)", session_id)
        updates = []

    turn_input = {
        "messages": updates + [HumanMessage(content=message)],
        "customer_id": customer_id,
        "business_id": user.business_id,
        "guest": user.is_guest,
        # Per-turn fields start clean even though the conversation persists.
        "needs_verification": False,
        "ticket_id": None,
        "needs_human": False,
        "resolution": None,
        "intent": None,
        "assigned_agent": None,
        "confidence": None,
        "guardrail_notes": guardrail_notes(masked_kinds),
    }

    try:
        output = app.state.graph.invoke(turn_input, config)
    except LLMNotConfiguredError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    except GraphRecursionError:
        try:
            snapshot = app.state.graph.get_state(config)
            tools = [c["name"] for c in current_turn_tool_calls(snapshot.values.get("messages", []))]
        except Exception:
            tools = ["(unavailable)"]
        logger.warning("Turn hit the step limit (session %s). Tools called: %s", session_id, tools)
        text = "Sorry, I couldn't finish working on that. Please rephrase, or ask for a human agent and I'll pass it on."
        insights.record_turn(business_id=user.business_id, customer_id=customer_id,
                             thread_id=config["configurable"]["thread_id"], message_id=None, desk=None,
                             outcome="no_answer", question=message, reply=text,
                             duration_ms=int((time.monotonic() - started) * 1000))
        return ChatResponse(response=text, session_id=session_id, assigned_agent=None, intent=None,
                            confidence=None, needs_human=False, ticket_id=None)
    except Exception as exc:
        unavailable = model_unavailable(exc)
        if unavailable:   # the AI provider is busy or down: tell the customer to try again, not "server error"
            text, wait = unavailable
            logger.warning("AI model unavailable (session %s): %s: %s", session_id, type(exc).__name__, exc)
            raise HTTPException(status_code=503, detail=text, headers={"Retry-After": str(wait)})
        logger.exception("Chat turn failed (session %s)", session_id)
        raise HTTPException(status_code=500, detail="Internal error while processing the message.")

    messages = output.get("messages", [])
    reply = current_turn_reply(messages) or "Your request has been received and routed to the right team."
    sources, tools_used = current_turn_sources(messages), current_turn_tool_calls(messages)
    action_ids = current_turn_action_ids(messages)
    # For the owner's dashboard: how this message ended (answered, couldn't answer, handed to a person...).
    outcome = insights.outcome_of(output.get("assigned_agent"), output.get("ticket_id"), sources, tools_used,
                                  action_ids, needs_verification=bool(output.get("needs_verification")))
    turn_id = insights.record_turn(
        business_id=user.business_id, customer_id=customer_id, thread_id=config["configurable"]["thread_id"],
        message_id=current_turn_reply_id(messages), desk=output.get("assigned_agent"), outcome=outcome,
        question=message, reply=reply, duration_ms=int((time.monotonic() - started) * 1000))
    return ChatResponse(
        response=reply,
        session_id=session_id,
        assigned_agent=output.get("assigned_agent"),
        intent=output.get("intent"),
        confidence=output.get("confidence"),
        needs_human=output.get("needs_human", False),
        ticket_id=output.get("ticket_id"),
        sources=sources,
        retrieved=current_turn_retrieved(messages),
        tools_used=tools_used,
        guardrails=output.get("guardrail_notes") or [],
        message_masked=message if masked_kinds else None,
        actions=actions_by_ids(action_ids, customer_id),
        needs_verification=bool(output.get("needs_verification")),
        turn_id=turn_id if outcome in insights.RATEABLE else None,
    )


def _ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _too_many(retry_after: int, text: str) -> HTTPException:
    minutes = max(1, round(retry_after / 60))
    return HTTPException(status_code=429, detail=text.format(wait=f"{minutes} minute{'s' if minutes != 1 else ''}"),
                         headers={"Retry-After": str(retry_after)})


def _guest_checks(user: AuthUser, http: Request) -> None:
    """Guests: the owner still allows them, and the per-address and per-business daily limits."""
    from app.business.service import get_profile
    profile = get_profile(user.business_id)
    if profile is None or not profile.guest_chat or not profile.is_open:
        raise HTTPException(status_code=401, detail="This help page now asks you to sign in first.")
    allowed, retry_after = app.state.guest_chat_limiter.hit(_ip(http))
    if not allowed:
        raise _too_many(retry_after, "Lots of messages from this network. Wait {wait}, or sign in with your order number.")
    allowed, retry_after = app.state.guest_daily_limiter.hit(user.business_id)
    if not allowed:
        raise _too_many(retry_after, "The assistant has answered as many guest questions as it can today. "
                                     "Sign in with your order number to keep chatting.")


@app.post("/api/v1/feedback", response_model=FeedbackResponse)
def rate_reply(body: FeedbackRequest, user: AuthUser = Depends(get_current_visitor)):
    """Thumbs up or down on one of your own replies (`turn_id` from the chat response). A thumbs down can
    say what went wrong; card numbers and the like in it are hidden. `rating: 0` takes the rating back."""
    try:
        return insights.rate(user.id, user.business_id, body.turn_id, body.rating, body.comment)
    except insights.NotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.get("/api/v1/sessions/{session_id}/messages", response_model=SessionHistory,
         response_model_exclude_none=True)
def session_history(session_id: str, user: AuthUser = Depends(get_current_visitor)):
    """One of the signed-in customer's conversations, to redraw the chat after a reload.

    Includes support messages and, under each reply that proposed a change, that request's current status.
    """
    log, last_update_id = thread_messages(app.state.graph, thread_id_for(user.id, session_id))
    rated = insights.replies_for(user.id, (m.get("message_id") for m in log))
    for m in log:
        info = rated.get(m.pop("message_id", None) or "")
        if info:
            m.update(info)
    return SessionHistory(session_id=session_id, messages=with_actions(log, user.id),
                          last_update_id=last_update_id)


@app.get("/api/v1/demo/accounts", response_model=List[DemoAccount])
def demo_accounts():
    """Demo sign-ins shown on the sign-in pages: customers of each demo business, and the owners (role
    "owner") who use the console and setup panel. Off with DEMO_MODE=false."""
    if not get_settings().demo_mode:
        raise HTTPException(status_code=404, detail="Not found")
    accounts = []
    with session_scope() as session:
        for account_id in (*DEMO_ACCOUNTS, *DEMO_TEAM):
            c = session.get(Customer, account_id)
            if c is not None and c.password_hash and c.disabled_at is None:
                b = c.business
                accounts.append(DemoAccount(name=c.name, email=c.email, plan=c.plan, password=DEMO_PASSWORD,
                                            role=c.role or "customer", business_slug=b.slug if b else None,
                                            business_name=b.name if b else None))
    return accounts


@app.get("/api/v1/businesses/default", response_model=PublicBusiness)
def default_business_info():
    """The business shown at / (404 if no business has been set up yet)."""
    return _public(resolve(None))


@app.get("/api/v1/businesses/{slug}", response_model=PublicBusiness)
def business_info(slug: str):
    """Name, assistant name and greeting for the chat page at /b/<slug>."""
    return _public(resolve(slug))


def _public(profile) -> PublicBusiness:
    greeting = profile.greeting or f"Hi, I'm {profile.bot_name}. How can I help you today?"
    return PublicBusiness(slug=profile.slug, name=profile.name, bot_name=profile.bot_name, currency=profile.currency,
                          greeting=greeting, chat_path=f"/b/{profile.slug}", open=profile.is_open,
                          guest_chat=profile.guest_chat, code_sign_in=profile.code_sign_in)


CLOSED_DETAIL = "This help page isn't open yet. The business still needs to confirm its email address."


# ---------- sign-in ----------

@app.post("/api/v1/auth/login", response_model=LoginResponse)
def login(body: LoginRequest, response: Response):
    """Check email and password; on success set the session cookie and return the token."""
    business = resolve(body.business)
    if not business.is_open:
        raise HTTPException(status_code=403, detail=CLOSED_DETAIL)
    try:
        user, token_version = authenticate(body.email, body.password, business_id=business.id)
    except AccountLocked as exc:
        minutes = max(1, round(exc.retry_after_seconds / 60))
        raise HTTPException(status_code=429,
                            detail=f"Too many failed sign-in attempts. Try again in {minutes} "
                                   f"minute{'s' if minutes != 1 else ''}.",
                            headers={"Retry-After": str(exc.retry_after_seconds)})
    except LoginFailed:
        raise HTTPException(status_code=401, detail="Email or password is incorrect.")
    if user.role != "customer":
        raise HTTPException(status_code=403, detail="This is a team account. Sign in on the staff console at /staff.")

    return _start_session(response, user, token_version)


def _start_session(response: Response, user: AuthUser, token_version: int) -> LoginResponse:
    """Create the signed token, set it as the session cookie, and return it."""
    token, expires = start_session(response, user, token_version, COOKIE_NAME)
    return LoginResponse(customer=_account(user), access_token=token, expires_at=expires)


@app.post("/api/v1/auth/register", response_model=LoginResponse, status_code=201)
def register(body: RegisterRequest, request: Request, response: Response):
    """Create a customer account (Free plan) with the business and sign it in."""
    business = resolve(body.business)
    if not business.is_open:
        raise HTTPException(status_code=403, detail=CLOSED_DETAIL)
    if not get_settings().registration_enabled:
        raise HTTPException(status_code=403, detail="New sign-ups are turned off. Contact support for an account.")
    try:  # typos don't count towards the limit; only real attempts do
        validate_registration(body.name, body.email, body.password)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    ip = request.client.host if request.client else "unknown"
    allowed, retry_after = app.state.registration_limiter.hit(ip)
    if not allowed:
        minutes = max(1, round(retry_after / 60))
        raise HTTPException(status_code=429,
                            detail=f"Too many new accounts from this network. Try again in {minutes} "
                                   f"minute{'s' if minutes != 1 else ''}.",
                            headers={"Retry-After": str(retry_after)})
    try:
        user, token_version = register_customer(body.name, body.email, body.password, business.id)
    except EmailTaken:
        raise HTTPException(status_code=409, detail="An account with this email already exists. Sign in instead.")
    logger.info("New customer registered: %s", user.id)
    response.status_code = 201
    return _start_session(response, user, token_version)


@app.post("/api/v1/auth/guest", response_model=LoginResponse, status_code=201)
def start_guest(body: GuestRequest, request: Request, response: Response):
    """Chat without an account: answers from the business's documents only. Ask about your own order and
    you're offered sign-in with the order number."""
    business = resolve(body.business)
    if not business.is_open:
        raise HTTPException(status_code=403, detail=CLOSED_DETAIL)
    if not business.guest_chat:
        raise HTTPException(status_code=403, detail=f"{business.name} asks you to sign in before chatting.")
    allowed, retry_after = app.state.guest_start_limiter.hit(_ip(request))
    if not allowed:
        raise _too_many(retry_after, "Lots of new chats from this network. Try again in {wait}, or sign in.")
    guest = visitors.start_guest(business.id)
    token, expires = start_session(response, guest, 0, COOKIE_NAME, minutes=visitors.GUEST_MINUTES)
    response.status_code = 201
    return LoginResponse(customer=_account(guest), access_token=token, expires_at=expires)


CODE_SENT = ("If {order} belongs to an account with that email, we've sent it a 6-digit code. It can take a "
             "minute; check spam too. The code works for 10 minutes.")


@app.post("/api/v1/auth/code", response_model=CodeStarted, status_code=202)
def request_code(body: CodeRequest, request: Request, background: BackgroundTasks):
    """Step 1 of signing in with an order number: email a code to the address on that order. The answer is
    the same whether or not the order and email match, so it can't be used to find out who ordered what."""
    business = resolve(body.business)
    if not business.is_open:
        raise HTTPException(status_code=403, detail=CLOSED_DETAIL)
    if not business.code_sign_in:
        raise HTTPException(status_code=403, detail=f"{business.name} doesn't offer sign-in with an order number. "
                                                    "Sign in with your password instead.")
    try:                    # typos don't count towards the limit; real requests do
        visitors.check_code_request(body.order_id, body.email)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    allowed, retry_after = app.state.code_limiter.hit(_ip(request))
    if not allowed:
        raise _too_many(retry_after, "You've asked for several codes. Try again in {wait}.")
    started = visitors.start_code(business.id, business.name, body.order_id, body.email)
    if started.email is not None:
        background.add_task(send_email, started.email)   # after the answer: a match takes no longer to answer
    return CodeStarted(challenge=started.challenge, note=CODE_SENT.format(order=visitors.normalize_order(body.order_id)))


@app.post("/api/v1/auth/code/verify", response_model=LoginResponse)
def verify_code(body: CodeVerify, request: Request, response: Response):
    """Step 2: the code from the email. Signs you in as the customer who placed the order (for up to a day)."""
    business = resolve(body.business)
    allowed, retry_after = app.state.code_verify_limiter.hit(_ip(request))
    if not allowed:
        raise _too_many(retry_after, "Too many tries from this network. Try again in {wait}.")
    try:
        user, token_version = visitors.verify_code(business.id, body.challenge, body.code)
    except visitors.CodeProblem as exc:
        raise HTTPException(status_code=400, detail=exc.message, headers={"X-Code-Problem": exc.reason})
    logger.info("Customer %s signed in with an order code", user.id)
    token, expires = start_session(response, user, token_version, COOKIE_NAME, minutes=visitors.CODE_SESSION_MINUTES)
    return LoginResponse(customer=_account(user), access_token=token, expires_at=expires)


@app.get("/api/v1/auth/options", response_model=AuthOptions)
def auth_options():
    """What the sign-in page should offer."""
    settings = get_settings()
    return AuthOptions(registration_enabled=settings.registration_enabled,
                       business_signup_enabled=settings.business_signup_enabled,
                       chat_retention_days=settings.chat_retention_days)


@app.post("/api/v1/auth/logout", status_code=204)
def logout():
    response = Response(status_code=204)
    response.delete_cookie(COOKIE_NAME, path="/")
    return response


@app.get("/api/v1/auth/me", response_model=Account)
def me(user: AuthUser = Depends(get_current_visitor)):
    """The signed-in customer, or the guest (role "guest"). 401 if nobody is signed in."""
    return _account(user)
