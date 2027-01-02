"""Setup panel API (/setup): a business owner sets up their assistant without help from a developer.

- create a business (public sign-up, rate-limited; off with BUSINESS_SIGNUP_ENABLED=false)
- business profile: name, assistant name, what you sell, tone, greeting, support email, currency
- help documents: add, edit, delete, and test what the assistant finds for a question
- customer words: word rules ("car, gari -> vehicle") and the searches that found nothing
- orders: import orders and customers from a CSV or Excel file (preview first), see and search them
- dashboard: how the assistant did, replies to look at, customers' ratings, the weekly summary email
- team: add support agents or owners, change roles, remove access

Everything except sign-up needs an owner session (the staff console cookie, role "owner").
"""
import json
from typing import Dict, List, Literal, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field

from app.api.account import base_url
from app.api.conversation import thread_messages
from app.api.schemas import ConversationMessage, StaffAccount
from app.auth import accounts
from app.auth.dependencies import STAFF_COOKIE_NAME, get_current_owner
from app.auth.service import AuthUser, EmailTaken, authenticate, validate_registration
from app.auth.session import start_session
from app.business import extract, insights, knowledge, order_import, orders, team, words
from app.business.service import (CURRENCIES, TONES, BusinessNotFound, SlugTaken, create_business, get_profile,
                                  update_profile, validate_slug)
from app.config import get_settings
from app.database.connection import session_scope
from app.database.models import STAFF_ROLES, Customer, KnowledgeDoc
from app.email.service import send

router = APIRouter(prefix="/api/v1/setup", tags=["setup panel"])


# ---------- models ----------

class BusinessSettings(BaseModel):
    id: str
    slug: str
    name: str
    bot_name: str
    about: str
    tone: Literal["friendly", "formal", "brief"]
    greeting: str
    support_email: Optional[str]
    currency: str
    chat_path: str = Field(description="Where customers chat with this business's assistant, e.g. /b/neel-threads")
    guest_chat: bool = Field(True, description="Visitors can ask questions without signing in (documents only).")
    code_sign_in: bool = Field(True, description="Customers can sign in with an order number and an emailed code.")


class SetupProgress(BaseModel):
    documents: int
    team_members: int
    customers: int
    profile_done: bool = Field(description="The owner described the business and set a greeting.")
    email_confirmed: bool = Field(True, description="The owner confirmed their email, so the help page is open.")
    missed_searches: int = Field(0, description="Customer searches that found nothing and still do.")
    to_review: int = Field(0, description="Replies that couldn't answer or were rated not helpful, not yet looked at.")
    orders: int = Field(0, description="Orders saved for this business (imported or from the demo).")


class SetupOverview(BaseModel):
    business: BusinessSettings
    progress: SetupProgress
    tones: dict
    currencies: List[str]


class BusinessUpdate(BaseModel):
    name: Optional[str] = Field(None, max_length=200)
    bot_name: Optional[str] = Field(None, max_length=200)
    about: Optional[str] = Field(None, max_length=2000)
    tone: Optional[str] = None
    greeting: Optional[str] = Field(None, max_length=1000)
    support_email: Optional[str] = Field(None, max_length=254)
    currency: Optional[str] = None
    guest_chat: Optional[bool] = None
    code_sign_in: Optional[bool] = None


class BusinessSignup(BaseModel):
    business_name: str = Field(..., max_length=200, examples=["Neel Threads"])
    slug: Optional[str] = Field(None, max_length=60, description="Link name; made from the business name if empty.")
    about: str = Field("", max_length=2000, examples=["Online clothing store in Lahore: lawn suits and kurtas."])
    currency: str = Field("USD", examples=["PKR"])
    owner_name: str = Field(..., max_length=200)
    email: str = Field(..., max_length=254)
    password: str = Field(..., max_length=256)


class SignupResponse(BaseModel):
    staff: StaffAccount
    business: BusinessSettings
    access_token: str
    email_confirmation_needed: bool = Field(description="True: we emailed a link; the help page opens once it's used.")


class DocSummary(BaseModel):
    doc_id: str
    title: str
    category: str
    source: str
    words: int
    updated_at: Optional[str]
    updated_by: Optional[str]
    stale: bool = Field(description=f"Not updated for {knowledge.STALE_AFTER_DAYS} days: check prices and policies.")


class DocDetail(DocSummary):
    body: str


class DocList(BaseModel):
    documents: List[DocSummary]
    categories: List[str]
    max_documents: int = knowledge.MAX_DOCS_PER_BUSINESS
    max_chars: int = knowledge.MAX_DOC_CHARS


class DocIn(BaseModel):
    title: str = Field("", max_length=300)
    category: Optional[str] = Field(None, max_length=60)
    body: str = Field(..., max_length=knowledge.MAX_DOC_CHARS + 5000)
    source: Optional[str] = Field(None, max_length=200, description="File name, when the text came from an upload.")


class SearchTest(BaseModel):
    query: str = Field(..., min_length=1, max_length=300, examples=["how long does delivery take to Multan"])


class SearchHit(BaseModel):
    source: str
    score: float
    text: str


class AddedWord(BaseModel):
    word: str = Field(description="The customer's word, e.g. car")
    added: str = Field(description="What was searched for too, e.g. vehicle")


class SearchTestResult(BaseModel):
    query: str
    results: List[SearchHit]
    note: str
    also_searched: List[AddedWord] = Field([], description="Words added by your word rules and the built-in list.")
    unknown_words: List[str] = Field([], description="The question's words your documents never use.")


class WordRuleOut(BaseModel):
    id: int
    customer_words: List[str] = Field(examples=[["car", "gari", "automobile"]])
    document_words: str = Field(examples=["vehicle"])
    in_documents: bool = Field(description="False: your documents don't use these words yet, so the rule finds nothing.")
    updated_at: Optional[str]
    updated_by: Optional[str]


class BuiltInWord(BaseModel):
    customer_words: str
    document_words: str


class WordList(BaseModel):
    rules: List[WordRuleOut]
    built_in: List[BuiltInWord]
    max_rules: int = words.MAX_RULES


class WordRuleIn(BaseModel):
    customer_words: str = Field(..., max_length=2000, description="Separated by commas.", examples=["car, gari, automobile"])
    document_words: str = Field(..., max_length=200, examples=["vehicle"])


class WordRuleSaved(BaseModel):
    rule: WordRuleOut
    merged: bool = Field(description="True: the words were added to your rule for the same document word.")
    note: str


class MissedSearchOut(BaseModel):
    id: int
    query: str = Field(description="The assistant's search, with emails and long numbers hidden.")
    times: int
    words: List[str] = Field(description="Its words your documents don't use.")
    first_seen: Optional[str]
    last_seen: Optional[str]


class MissedList(BaseModel):
    searches: List[MissedSearchOut]
    days: int = words.MISSED_DAYS


class OutcomeCounts(BaseModel):
    questions: int = Field(description="Messages that asked something: answered + no_answer + handoff.")
    answered: int = Field(description="Answered from the documents or the customer's records, or a change prepared.")
    no_answer: int = Field(description="Searched, but had nothing to answer with.")
    handoff: int = Field(description="Passed to a person.")
    blocked: int = Field(description="Stopped by a safety check.")
    small_talk: int
    asked_to_verify: int = Field(0, description="Guests asked to sign in with their order number first.")
    answered_share: Optional[float] = Field(description="answered / questions, 0 to 1. Empty with no questions.")


class DayCounts(BaseModel):
    date: str
    answered: int
    no_answer: int
    handoff: int


class RefundCounts(BaseModel):
    asked: int = Field(description="Refunds customers confirmed in the period.")
    approved: int
    approved_amount: str
    declined: int
    waiting: int = Field(description="Still waiting for a team member.")


class WeeklyEmailState(BaseModel):
    on: bool
    last_sent: Optional[str] = Field(description="When the last one was sent (or the weekly clock started).")


class Dashboard(OutcomeCounts):
    days: int
    from_: str = Field(alias="from")
    to: str
    previous: OutcomeCounts = Field(description="The same numbers for the period just before, for comparison.")
    chats: int
    customers: int = Field(description="Signed-in customers who chatted.")
    guests: int = Field(0, description="Guests (no account) who chatted.")
    typical_reply_seconds: Optional[float] = Field(description="Median time to answer a question.")
    ratings: Dict[str, int] = Field(description='{"helpful": n, "not_helpful": n} for replies in the period.')
    per_day: List[DayCounts]
    desks: Dict[str, int] = Field(description="Questions per desk: billing_agent, technical_agent, general_agent.")
    refunds: RefundCounts
    safety: Dict[str, int] = Field(description="stopped, hidden_numbers, replies_corrected.")
    to_review: Dict[str, int] = Field(description="unanswered, not_helpful: replies in the period not yet looked at.")
    missed_searches: int
    weekly_email: WeeklyEmailState

    model_config = {"populate_by_name": True}


class ReviewItem(BaseModel):
    turn_id: int
    question: str
    reply: str
    desk: Optional[str]
    created_at: Optional[str]
    comment: Optional[str] = Field(description="The customer's note with a thumbs down.")
    can_open: bool = Field(description="False once the chat itself was deleted.")


class TurnChat(BaseModel):
    customer: Optional[str]
    messages: List[ConversationMessage]
    highlight: Optional[int] = Field(description="Index of the reply this was about.")


class WeeklyEmailSetting(BaseModel):
    on: bool


class SummarySent(BaseModel):
    to: str
    status: str
    note: str


class Member(BaseModel):
    id: str
    name: str
    email: str
    role: str
    role_label: str
    active: bool
    status: Literal["active", "invited", "removed"]
    last_sign_in: Optional[str]
    added: Optional[str]
    is_you: bool


class MemberAdded(Member):
    invite_link: Optional[str] = Field(None, description="For invites: the link we emailed, to share another way too.")


class InviteLink(BaseModel):
    member: Member
    invite_link: str


class MemberIn(BaseModel):
    name: str = Field(..., max_length=200)
    email: str = Field(..., max_length=254)
    password: Optional[str] = Field(None, max_length=256,
                                    description="Leave out to invite them by email (they choose their own password).")
    role: Literal["staff", "owner"] = "staff"


class RoleIn(BaseModel):
    role: Literal["staff", "owner"]


# ---------- helpers ----------

def _settings_out(profile) -> BusinessSettings:
    return BusinessSettings(id=profile.id, slug=profile.slug, name=profile.name, bot_name=profile.bot_name,
                            about=profile.about, tone=profile.tone, greeting=profile.greeting,
                            support_email=profile.support_email, currency=profile.currency,
                            chat_path=f"/b/{profile.slug}", guest_chat=profile.guest_chat,
                            code_sign_in=profile.code_sign_in)


def _progress(business_id: str, profile) -> SetupProgress:
    with session_scope() as s:
        docs = s.query(KnowledgeDoc).filter(KnowledgeDoc.business_id == business_id).count()
        members = (s.query(Customer).filter(Customer.business_id == business_id, Customer.role.in_(STAFF_ROLES),
                                            Customer.disabled_at.is_(None)).count())
        customers = s.query(Customer).filter(Customer.business_id == business_id, Customer.role == "customer").count()
    return SetupProgress(documents=docs, team_members=members, customers=customers,
                         profile_done=bool(profile.about and profile.greeting), email_confirmed=profile.is_open,
                         missed_searches=words.open_count(business_id),
                         to_review=insights.open_review_count(business_id), orders=orders.count(business_id))


def _bad(exc: Exception, status: int = 422):
    raise HTTPException(status_code=status, detail=str(exc))


# ---------- sign-up: a new business and its owner ----------

@router.post("/signup", response_model=SignupResponse, status_code=201)
def signup(body: BusinessSignup, request: Request, response: Response, background: BackgroundTasks):
    """Create a business and its owner account, and sign the owner in to the console and setup panel."""
    settings = get_settings()
    if not settings.business_signup_enabled:
        raise HTTPException(status_code=403, detail="New businesses can't sign up here. Contact the administrator.")
    try:  # typos don't count towards the limit; only real attempts do
        validate_registration(body.owner_name, body.email, body.password)
        if body.slug:
            validate_slug(body.slug)
    except ValueError as exc:
        _bad(exc)
    limiter = request.app.state.business_signup_limiter
    allowed, retry_after = limiter.hit(request.client.host if request.client else "unknown")
    if not allowed:
        minutes = max(1, round(retry_after / 60))
        raise HTTPException(status_code=429, detail=f"Too many new businesses from this network. Try again in "
                                                    f"{minutes} minute{'s' if minutes != 1 else ''}.",
                            headers={"Retry-After": str(retry_after)})
    try:
        profile, _owner_id = create_business(body.business_name, body.owner_name, body.email, body.password,
                                             slug=body.slug, about=body.about, currency=body.currency)
    except EmailTaken:
        raise HTTPException(status_code=409, detail="That email already has a team account. Sign in on the "
                                                    "staff console instead, or use another email.")
    except SlugTaken as exc:
        _bad(exc, 409)
    except ValueError as exc:
        _bad(exc)
    user, version = authenticate(body.email, body.password, staff=True)
    token, _expires = start_session(response, user, version, STAFF_COOKIE_NAME)
    response.status_code = 201
    needed = not profile.is_open
    if needed:
        email = accounts.verification_email(user.id, base_url(request))
        if email is not None:
            background.add_task(send, email)
    from app.api.staff import _staff_account
    return SignupResponse(staff=_staff_account(user), business=_settings_out(profile), access_token=token,
                          email_confirmation_needed=needed)


@router.post("/verification-email", response_model=dict)
def resend_verification(request: Request, background: BackgroundTasks, owner: AuthUser = Depends(get_current_owner)):
    """Send the "confirm your email" link again (up to 3 times an hour)."""
    profile = get_profile(owner.business_id)
    if profile is not None and profile.is_open:
        raise HTTPException(status_code=409, detail="Your help page is already open. Nothing to confirm.")
    email = accounts.verification_email(owner.id, base_url(request))
    if email is None:
        raise HTTPException(status_code=429, detail="We've sent a few links already. Check your inbox and spam "
                                                    "folder, or try again in an hour.")
    background.add_task(send, email)
    return {"detail": f"Sent. Check {owner.email} for the link."}


# ---------- business profile ----------

@router.get("/business", response_model=SetupOverview)
def get_business(owner: AuthUser = Depends(get_current_owner)):
    """The business profile, how far setup has got, and the allowed tones and currencies."""
    profile = get_profile(owner.business_id)
    if profile is None:
        raise HTTPException(status_code=404, detail="Business not found.")
    return SetupOverview(business=_settings_out(profile), progress=_progress(owner.business_id, profile),
                         tones=TONES, currencies=list(CURRENCIES))


@router.put("/business", response_model=SetupOverview)
def put_business(body: BusinessUpdate, owner: AuthUser = Depends(get_current_owner)):
    """Change any of the profile fields (only the ones sent). The assistant uses them from the next message."""
    try:
        profile = update_profile(owner.business_id, **body.model_dump(exclude_unset=True))
    except BusinessNotFound as exc:
        _bad(exc, 404)
    except ValueError as exc:
        _bad(exc)
    return SetupOverview(business=_settings_out(profile), progress=_progress(owner.business_id, profile),
                         tones=TONES, currencies=list(CURRENCIES))


# ---------- help documents ----------

@router.get("/knowledge", response_model=DocList)
def list_documents(owner: AuthUser = Depends(get_current_owner)):
    return DocList(documents=knowledge.list_docs(owner.business_id), categories=list(knowledge.SUGGESTED_CATEGORIES))


@router.post("/knowledge", response_model=DocSummary, status_code=201)
def add_document(body: DocIn, owner: AuthUser = Depends(get_current_owner)):
    """Add a document: typed in, pasted, or the text of an uploaded .md/.txt file (send its name as `source`)."""
    try:
        return knowledge.save_doc(owner.business_id, body.title, body.body, body.category,
                                  source=body.source or "editor", author=owner.name)
    except knowledge.KnowledgeError as exc:
        _bad(exc)


class ExtractedDoc(BaseModel):
    title: str
    body: str = Field(..., description="The text as markdown: `## ` lines are sections.")
    kind: str = Field(..., description="pdf, word or text")
    source: str = Field(..., description="The file's name, to send back as `source` when saving.")
    words: int
    pages: Optional[int] = None
    sections: List[str]
    warnings: List[str] = Field(..., description="What to check in the preview, in plain words.")


async def _read_upload(request: Request, limit: int) -> bytes:
    """The request body, refusing anything bigger than `limit` without reading it all."""
    too_big = HTTPException(status_code=413, detail=f"The file is too big. The limit is {limit // 1024 // 1024} MB.")
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > limit:
        raise too_big
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise too_big
        chunks.append(chunk)
    return b"".join(chunks)


@router.post("/knowledge/extract", response_model=ExtractedDoc,
             openapi_extra={"requestBody": {"required": True, "content": {
                 "application/octet-stream": {"schema": {"type": "string", "format": "binary"}}}}})
async def extract_document(request: Request, filename: str = Query(..., min_length=1, max_length=200),
                           owner: AuthUser = Depends(get_current_owner)):
    """Read the text out of a PDF, Word (.docx), .txt or .md file, for the owner to check. Nothing is saved:
    send the checked text to POST /knowledge (with the file's name as `source`) to add it. Send the file's
    bytes as the request body and its name as `?filename=`."""
    allowed, retry_after = request.app.state.extract_limiter.hit(owner.business_id)
    if not allowed:
        raise HTTPException(status_code=429, detail="You've uploaded a lot of files in the last few minutes. "
                            "Wait a little, then try again.", headers={"Retry-After": str(retry_after)})
    data = await _read_upload(request, extract.MAX_FILE_BYTES)
    try:
        result = await run_in_threadpool(extract.extract, filename, data)
    except extract.ExtractError as exc:
        _bad(exc)
    return ExtractedDoc(title=result.title, body=result.body, kind=result.kind, source=filename.strip()[:200],
                        words=result.words, pages=result.pages, sections=result.sections, warnings=result.warnings)


@router.get("/knowledge/{doc_id}", response_model=DocDetail)
def get_document(doc_id: str, owner: AuthUser = Depends(get_current_owner)):
    try:
        return knowledge.get_doc(owner.business_id, doc_id)
    except knowledge.DocNotFound as exc:
        _bad(exc, 404)


@router.put("/knowledge/{doc_id}", response_model=DocSummary)
def update_document(doc_id: str, body: DocIn, owner: AuthUser = Depends(get_current_owner)):
    try:
        return knowledge.save_doc(owner.business_id, body.title, body.body, body.category, doc_id=doc_id,
                                  source=body.source or "editor", author=owner.name)
    except knowledge.DocNotFound as exc:
        _bad(exc, 404)
    except knowledge.KnowledgeError as exc:
        _bad(exc)


@router.delete("/knowledge/{doc_id}", status_code=204)
def delete_document(doc_id: str, owner: AuthUser = Depends(get_current_owner)):
    try:
        knowledge.delete_doc(owner.business_id, doc_id)
    except knowledge.DocNotFound as exc:
        _bad(exc, 404)
    return Response(status_code=204)


@router.post("/knowledge/search", response_model=SearchTestResult)
def test_search(body: SearchTest, owner: AuthUser = Depends(get_current_owner)):
    """What the assistant would find in your documents for a customer's question (no AI call, no cost)."""
    found = knowledge.knowledge_for(owner.business_id).lookup(body.query, k=get_settings().retrieval_top_k)
    hits = [SearchHit(source=r.chunk.header, score=round(r.score, 2), text=r.chunk.text[:600]) for r in found.results]
    note = ("The assistant answers from these sections." if hits else
            "Nothing matched. The assistant would say it doesn't know and offer a person. If your documents "
            "call it something else, tell the assistant which word they use. If they don't cover it, add a "
            "document that answers this question.")
    return SearchTestResult(query=body.query, results=hits, note=note,
                            also_searched=[AddedWord(word=w, added=a) for w, a in found.words.added],
                            unknown_words=found.words.unknown)


# ---------- customer words ----------

@router.get("/words", response_model=WordList)
def list_words(owner: AuthUser = Depends(get_current_owner)):
    """Your word rules, and the ones built in for every business."""
    return WordList(rules=words.list_rules(owner.business_id),
                    built_in=[BuiltInWord(customer_words=c, document_words=d) for c, d in words.built_in()])


@router.post("/words", response_model=WordRuleSaved, status_code=201)
def add_words(body: WordRuleIn, owner: AuthUser = Depends(get_current_owner)):
    """When customers say one of `customer_words`, also search for `document_words`. A rule for a document word
    you already have a rule for is added to that rule."""
    try:
        rule, merged, note = words.save_rule(owner.business_id, body.customer_words, body.document_words,
                                             author=owner.name)
    except words.WordError as exc:
        _bad(exc)
    return WordRuleSaved(rule=rule, merged=merged, note=note)


@router.put("/words/{rule_id}", response_model=WordRuleSaved)
def update_words(rule_id: int, body: WordRuleIn, owner: AuthUser = Depends(get_current_owner)):
    try:
        rule, merged, note = words.save_rule(owner.business_id, body.customer_words, body.document_words,
                                             rule_id=rule_id, author=owner.name)
    except words.RuleNotFound as exc:
        _bad(exc, 404)
    except words.WordError as exc:
        _bad(exc)
    return WordRuleSaved(rule=rule, merged=merged, note=note)


@router.delete("/words/{rule_id}", status_code=204)
def delete_words(rule_id: int, owner: AuthUser = Depends(get_current_owner)):
    try:
        words.delete_rule(owner.business_id, rule_id)
    except words.RuleNotFound as exc:
        _bad(exc, 404)
    return Response(status_code=204)


@router.get("/missed", response_model=MissedList)
def list_missed(owner: AuthUser = Depends(get_current_owner)):
    """Searches the assistant made for customers in the last 90 days that found nothing, and still find
    nothing today. Most frequent first."""
    return MissedList(searches=words.missed(owner.business_id))


@router.post("/missed/{miss_id}/dismiss", status_code=204)
def dismiss_missed(miss_id: int, owner: AuthUser = Depends(get_current_owner)):
    try:
        words.dismiss(owner.business_id, miss_id)
    except words.RuleNotFound as exc:
        _bad(exc, 404)
    return Response(status_code=204)


@router.post("/missed/dismiss-all", status_code=204)
def dismiss_all_missed(owner: AuthUser = Depends(get_current_owner)):
    words.dismiss_all(owner.business_id)
    return Response(status_code=204)


# ---------- dashboard ----------

@router.get("/dashboard", response_model=Dashboard, response_model_by_alias=True)
def dashboard(days: int = Query(7, description="7, 30 or 90"),
              tz: int = Query(0, ge=-14 * 60, le=14 * 60, description="Your time zone's offset from UTC in minutes "
                                                                     "(Pakistan: 300), so days start at your midnight."),
              owner: AuthUser = Depends(get_current_owner)):
    """How the assistant did in the last 7, 30 or 90 days, with the period before for comparison. Counting
    starts from version 2.6: earlier chats aren't in it."""
    if days not in insights.PERIODS:
        _bad(ValueError("days must be 7, 30 or 90."))
    return insights.summary(owner.business_id, days, tz)


@router.get("/dashboard/replies", response_model=List[ReviewItem])
def replies_to_review(kind: Literal["unanswered", "not_helpful"], owner: AuthUser = Depends(get_current_owner)):
    """Replies from the last 90 days that couldn't answer (`unanswered`) or that customers rated not helpful
    (`not_helpful`), newest first, until marked as looked at."""
    return insights.to_review(owner.business_id, kind)


@router.post("/dashboard/replies/{turn_id}/reviewed", status_code=204)
def reply_reviewed(turn_id: int, owner: AuthUser = Depends(get_current_owner)):
    try:
        insights.mark_reviewed(owner.business_id, turn_id)
    except insights.NotFound as exc:
        _bad(exc, 404)
    return Response(status_code=204)


@router.get("/dashboard/replies/{turn_id}/chat", response_model=TurnChat)
def reply_chat(turn_id: int, request: Request, owner: AuthUser = Depends(get_current_owner)):
    """The whole chat a reply came from, with that reply marked."""
    try:
        thread_id, message_id = insights.turn_thread(owner.business_id, turn_id)
    except insights.NotFound as exc:
        _bad(exc, 404)
    log, _ = thread_messages(request.app.state.graph, thread_id)
    highlight = next((i for i, m in enumerate(log) if message_id and m.get("message_id") == message_id), None)
    with session_scope() as s:
        c = s.get(Customer, thread_id.split(":", 1)[0])
        name = c.name if c is not None and c.business_id == owner.business_id else None
    return TurnChat(customer=name, messages=log, highlight=highlight)


@router.put("/dashboard/weekly-email", status_code=204)
def weekly_email_setting(body: WeeklyEmailSetting, owner: AuthUser = Depends(get_current_owner)):
    """Turn the weekly summary email on or off for all the business's owners."""
    insights.set_weekly_email(owner.business_id, body.on)
    return Response(status_code=204)


@router.post("/dashboard/weekly-email/send", response_model=SummarySent)
def send_summary_now(request: Request, owner: AuthUser = Depends(get_current_owner)):
    """Email this week's summary to yourself now (3 an hour), to see what it looks like."""
    if not insights.can_receive(owner.email):
        _bad(ValueError(f"{owner.email} is a demo address that can't receive email. Sign in with an owner "
                        "account that uses your real email address to try this."), 409)
    allowed, retry_after = request.app.state.summary_email_limiter.hit(owner.id)
    if not allowed:
        raise HTTPException(status_code=429, detail=f"You've sent this 3 times in the last hour. Try again in "
                                                    f"{max(1, retry_after // 60)} minutes.",
                            headers={"Retry-After": str(retry_after)})
    status = send(insights.weekly_email(owner.business_id, owner.email, owner.name, base_url(request)))
    note = {"sent": f"Sent to {owner.email}. It can take a minute to arrive; check spam too.",
            "logged": "Not sent: EMAIL_BACKEND is console, so it was written to the outbox at /dev/outbox instead.",
            }.get(status, "Sending failed. The server log says why; check your email settings.")
    return SummarySent(to=owner.email, status=status, note=note)


# ---------- team ----------

@router.get("/team", response_model=List[Member])
def list_members(owner: AuthUser = Depends(get_current_owner)):
    return team.list_team(owner)


@router.post("/team", response_model=MemberAdded, status_code=201)
def add_member(body: MemberIn, request: Request, background: BackgroundTasks,
               owner: AuthUser = Depends(get_current_owner)):
    """Add a support agent (approves refunds, answers tickets) or another owner.

    Without a password (the usual way) they're invited: we email them a link to choose their own password,
    and the link is also returned so the owner can send it by WhatsApp. With a password they can sign in
    straight away with it.
    """
    try:
        member = team.add_member(owner, body.name, body.email, body.password, body.role)
    except EmailTaken:
        raise HTTPException(status_code=409, detail="That email already has an account. Use another email.")
    except ValueError as exc:
        _bad(exc)
    if member["status"] != "invited":
        return member
    link, email = accounts.invite_email(owner, member["id"], base_url(request))
    background.add_task(send, email)
    return {**member, "invite_link": link}


@router.post("/team/{member_id}/invite-link", response_model=InviteLink)
def new_invite_link(member_id: str, request: Request, background: BackgroundTasks,
                    owner: AuthUser = Depends(get_current_owner)):
    """A fresh invite link for someone who hasn't joined yet (the old one stops working). Emailed again too."""
    try:
        link, email = accounts.invite_email(owner, member_id, base_url(request))
    except LookupError as exc:
        _bad(exc, 404)
    background.add_task(send, email)
    member = next(m for m in team.list_team(owner) if m["id"] == member_id)
    return InviteLink(member=member, invite_link=link)


@router.post("/team/{member_id}/role", response_model=Member)
def change_role(member_id: str, body: RoleIn, owner: AuthUser = Depends(get_current_owner)):
    try:
        return team.set_role(owner, member_id, body.role)
    except team.MemberNotFound as exc:
        _bad(exc, 404)
    except team.TeamError as exc:
        _bad(exc, 409)


@router.post("/team/{member_id}/disable", response_model=Member)
def disable_member(member_id: str, owner: AuthUser = Depends(get_current_owner)):
    """Remove someone's access: they're signed out at once and can't sign in again until re-enabled."""
    try:
        return team.disable(owner, member_id)
    except team.MemberNotFound as exc:
        _bad(exc, 404)
    except team.TeamError as exc:
        _bad(exc, 409)


@router.post("/team/{member_id}/enable", response_model=Member)
def enable_member(member_id: str, owner: AuthUser = Depends(get_current_owner)):
    try:
        return team.enable(owner, member_id)
    except team.MemberNotFound as exc:
        _bad(exc, 404)


# ---------- orders ----------

class ImportRole(BaseModel):
    key: str
    label: str
    hint: str
    more: bool = Field(description="Shown under 'More columns'.")


class ImportProblem(BaseModel):
    row: int = Field(description="Row number in the file, as a spreadsheet shows it.")
    order: Optional[str]
    message: str


class ImportSample(BaseModel):
    row: int
    number: str
    change: Literal["new", "update", "same"]
    changes: List[str] = Field(description="For updates: what changes (status, tracking, ...).")
    name: Optional[str]
    email: Optional[str]
    phone: Optional[str]
    status: Optional[str]
    stage: str
    amount: Optional[float]
    date: Optional[str]
    items: Optional[str]
    courier: Optional[str]
    tracking_number: Optional[str]
    payment: Optional[str]


class ImportCounts(BaseModel):
    rows: int
    orders: int = Field(description="Orders found in the file (rows with the same order number are one order).")
    new_orders: int
    updated_orders: int
    unchanged_orders: int
    new_customers: int
    skipped: int = Field(description="Orders or rows that can't be imported; see problems.")
    problems: List[ImportProblem] = Field(description=f"The first {order_import.MAX_PROBLEMS}.")
    notes: List[str] = Field(description="What to check, in plain words.")


class ImportPreview(ImportCounts):
    file_name: str
    kind: Literal["csv", "xlsx"]
    sheet: Optional[str]
    headers: List[str] = Field(description="The file's column headings.")
    columns: Dict[str, str] = Field(description="Which heading is used for what: role -> heading.")
    roles: List[ImportRole]
    date_order: Literal["day_first", "month_first"]
    date_order_needed: bool = Field(description="Dates like 03/04/2026: the owner should say which is the day.")
    sample: List[ImportSample]
    can_import: bool


class ImportDone(ImportCounts):
    import_id: int


class OrderRow(BaseModel):
    number: str
    customer: Optional[str]
    email: Optional[str]
    phone: Optional[str]
    amount: float
    status: str
    stage: str = Field(description="What the status means: " + ", ".join(orders.STAGES) + ".")
    date: Optional[str]
    items: Optional[str]
    courier: Optional[str]
    tracking_number: Optional[str]
    payment: Optional[str]


class ImportRecord(BaseModel):
    id: int
    file_name: str
    created_at: Optional[str]
    created_by: Optional[str]
    rows: int
    orders_added: int
    orders_updated: int
    orders_unchanged: int
    customers_added: int
    skipped: int


class OrdersOverview(BaseModel):
    total: int
    customers: int
    by_stage: Dict[str, int]
    query: str
    matched: int
    orders: List[OrderRow]
    imports: List[ImportRecord]


def _import_options(columns: Optional[str]) -> Optional[Dict[str, str]]:
    if not columns:
        return None
    try:
        value = json.loads(columns)
    except ValueError:
        value = None
    if not isinstance(value, dict):
        _bad(ValueError("columns must be a JSON object, like {\"number\": \"Order #\"}."))
    return {str(k): str(v) for k, v in value.items() if isinstance(v, str)}


def _limit_imports(request: Request, owner: AuthUser) -> None:
    allowed, retry_after = request.app.state.import_limiter.hit(owner.business_id)
    if not allowed:
        raise HTTPException(status_code=429, detail="You've read a lot of order files in the last few minutes. "
                            "Wait a little, then try again.", headers={"Retry-After": str(retry_after)})


_FILE_BODY = {"requestBody": {"required": True, "content": {
    "application/octet-stream": {"schema": {"type": "string", "format": "binary"}}}}}
_FILENAME = Query(..., min_length=1, max_length=200, description="The file's name: .csv or .xlsx.")
_COLUMNS = Query(None, max_length=4000, description='Which column is which, as JSON: {"number": "Order #", ...}. '
                                                     "Leave out to let the server guess (the preview shows its guess).")
_DATE_ORDER = Query(None, description="day_first (25/12/2026) or month_first (12/25/2026). Leave out to guess.")


@router.get("/orders", response_model=OrdersOverview)
def list_orders(q: str = Query("", max_length=100, description="Order number, name, email, phone or tracking number."),
                owner: AuthUser = Depends(get_current_owner)):
    """The business's orders (newest 50, or those matching q), counts by status, and the last 5 imports."""
    return orders.overview(owner.business_id, q)


@router.post("/orders/preview", response_model=ImportPreview, openapi_extra=_FILE_BODY)
async def preview_orders(request: Request, filename: str = _FILENAME, columns: Optional[str] = _COLUMNS,
                         date_order: Optional[Literal["day_first", "month_first"]] = _DATE_ORDER,
                         owner: AuthUser = Depends(get_current_owner)):
    """Check an orders file without saving anything: which column is which, how many orders are new or
    updated, a few orders as they'd be saved, and the rows that can't be imported. Send the file's bytes as
    the request body. Send it again with the owner's corrected `columns` to see the result of the change."""
    _limit_imports(request, owner)
    chosen = _import_options(columns)
    data = await _read_upload(request, order_import.MAX_FILE_BYTES)
    try:
        return await run_in_threadpool(order_import.preview, owner.business_id, filename, data, chosen, date_order)
    except order_import.OrderFileError as exc:
        _bad(exc)


@router.post("/orders/import", response_model=ImportDone, openapi_extra=_FILE_BODY)
async def import_orders(request: Request, filename: str = _FILENAME, columns: Optional[str] = _COLUMNS,
                        date_order: Optional[Literal["day_first", "month_first"]] = _DATE_ORDER,
                        owner: AuthUser = Depends(get_current_owner)):
    """Import the file checked in the preview (same file, same `columns`): new orders are added, orders
    already here are updated, and new customers are created without a password. All or nothing."""
    _limit_imports(request, owner)
    chosen = _import_options(columns)
    data = await _read_upload(request, order_import.MAX_FILE_BYTES)
    try:
        return await run_in_threadpool(order_import.run_import, owner.business_id, owner.name, filename, data,
                                       chosen, date_order)
    except order_import.OrderFileError as exc:
        _bad(exc)
    except order_import.ImportBusy as exc:
        _bad(exc, 409)
