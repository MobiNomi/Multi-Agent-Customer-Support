"""Account links API: forgot password, reset password, confirm email, accept a team invite, change password.

The page for all of them is /account (app/static/account.html). Links in emails look like
/account#reset=<secret>; the secret travels to the server only in a POST body, never in an address.
"""
from typing import Literal, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app import privacy
from app.auth import accounts
from app.auth.dependencies import COOKIE_NAME, STAFF_COOKIE_NAME, get_current_customer, get_current_staff
from app.auth.links import LinkInvalid
from app.auth.service import EMAIL_PATTERN, AccountLocked, AuthUser
from app.auth.session import start_session
from app.business.service import resolve
from app.config import get_settings
from app.email.service import send

router = APIRouter(tags=["accounts"])

FORGOT_DETAIL = ("If that email has an account, we've sent it a link to choose a new password. "
                 "Check your inbox, and your spam folder, in a minute.")


class ForgotPassword(BaseModel):
    email: str = Field(..., max_length=254, examples=["fatima@example.com"])
    business: Optional[str] = Field(None, max_length=60, description="Customers: the business's link name.")
    team: bool = Field(False, description="True for team accounts (staff console and setup panel).")


class LinkCheck(BaseModel):
    token: str = Field(..., max_length=200)
    purpose: Literal["reset_password", "verify_email", "invite"]


class LinkInfo(BaseModel):
    purpose: str
    name: str
    email_hint: str
    business_name: str
    role: str


class TokenOnly(BaseModel):
    token: str = Field(..., max_length=200)


class TokenPassword(BaseModel):
    token: str = Field(..., max_length=200)
    password: str = Field(..., max_length=256)


class ChangePassword(BaseModel):
    current_password: str = Field(..., max_length=256)
    new_password: str = Field(..., max_length=256)


class Done(BaseModel):
    detail: str
    redirect: str = Field(description="Where the page should go next.")


def base_url(request: Request) -> str:
    """The address used in emailed links: PUBLIC_BASE_URL, or the address this request came to."""
    return get_settings().public_base_url or str(request.base_url).rstrip("/")


def _sign_in(response: Response, user: AuthUser, version: int) -> None:
    start_session(response, user, version, STAFF_COOKIE_NAME if user.is_staff else COOKIE_NAME)


def _gone(exc: LinkInvalid):
    raise HTTPException(status_code=410, detail=exc.message)


def _locked(exc: AccountLocked):
    minutes = max(1, round(exc.retry_after_seconds / 60))
    raise HTTPException(status_code=429, detail=f"Too many wrong passwords. Try again in {minutes} "
                                                f"minute{'s' if minutes != 1 else ''}.",
                        headers={"Retry-After": str(exc.retry_after_seconds)})


@router.post("/api/v1/account/forgot-password", status_code=202, response_model=dict)
def forgot_password(body: ForgotPassword, request: Request, background: BackgroundTasks):
    """Email a link to choose a new password. The answer is the same whether or not the email has an account."""
    if not EMAIL_PATTERN.match(body.email.strip()):
        raise HTTPException(status_code=422, detail="Enter an email address like name@example.com.")
    allowed, retry_after = request.app.state.reset_limiter.hit(request.client.host if request.client else "unknown")
    if not allowed:
        raise HTTPException(status_code=429, detail="Too many requests from this network. Try again later.",
                            headers={"Retry-After": str(retry_after)})
    business_id = None if body.team else resolve(body.business).id
    email = accounts.password_reset_email(body.email, base_url(request), business_id=business_id, staff=body.team)
    if email is not None:
        background.add_task(send, email)
    return {"detail": FORGOT_DETAIL}


@router.post("/api/v1/account/links/check", response_model=LinkInfo,
             responses={410: {"description": "The link doesn't work: `reason` is unknown (cut off or wrong), "
                                             "expired, used or removed; `can_renew` says whether "
                                             "/links/renew can email a new one; `sign_in` is where to sign in."}})
def check_link(body: LinkCheck):
    """Whether a link still works, and who it's for (name, a hint of the email, the business)."""
    try:
        return accounts.link_info(body.token, body.purpose).__dict__
    except LinkInvalid as exc:
        dead = accounts.dead_link(body.token, body.purpose, exc)
        return JSONResponse(status_code=410, content=dead.__dict__)


@router.post("/api/v1/account/links/renew", status_code=202, response_model=dict)
def renew_link(body: LinkCheck, request: Request, background: BackgroundTasks):
    """"Email me a new link" from a link that expired or was used. The new link goes to the account's own
    email address, so this only helps the person who received the first one."""
    allowed, retry_after = request.app.state.reset_limiter.hit(request.client.host if request.client else "unknown")
    if not allowed:
        raise HTTPException(status_code=429, detail="Too many requests from this network. Try again later.",
                            headers={"Retry-After": str(retry_after)})
    detail, email = accounts.renew_link(body.token, body.purpose, base_url(request))
    if email is not None:
        background.add_task(send, email)
    return {"detail": detail, "sent": email is not None}


@router.post("/api/v1/account/reset-password", response_model=Done)
def reset_password(body: TokenPassword, response: Response):
    """Choose a new password with a reset link. Signs out every other session and signs this one in."""
    try:
        user, version = accounts.reset_password(body.token, body.password)
    except LinkInvalid as exc:
        _gone(exc)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    _sign_in(response, user, version)
    return Done(detail="Your password has been changed, and you're signed in.", redirect=accounts.where_to_go(user))


@router.post("/api/v1/account/verify-email", response_model=Done)
def verify_email(body: TokenOnly):
    """Confirm an email address. For a business owner this opens the business's help page to customers."""
    try:
        user = accounts.verify_email(body.token)
    except LinkInvalid as exc:
        _gone(exc)
    if user.is_owner:
        return Done(detail=f"Email confirmed. {user.business_name}'s help page is now open to customers.",
                    redirect="/setup")
    return Done(detail="Email confirmed.", redirect=accounts.where_to_go(user))


@router.post("/api/v1/account/accept-invite", response_model=Done)
def accept_invite(body: TokenPassword, response: Response):
    """Join a business's team: choose a password with the invite link and get signed in to the console."""
    try:
        user, version = accounts.accept_invite(body.token, body.password)
    except LinkInvalid as exc:
        _gone(exc)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    _sign_in(response, user, version)
    return Done(detail=f"Welcome to {user.business_name}'s support team.", redirect="/staff")


def _change(user: AuthUser, body: ChangePassword, response: Response) -> Done:
    try:
        user, version = accounts.change_password(user.id, body.current_password, body.new_password)
    except AccountLocked as exc:
        _locked(exc)
    except accounts.WrongPassword:
        raise HTTPException(status_code=400, detail="Your current password isn't right.")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    _sign_in(response, user, version)      # a fresh cookie: this device stays signed in, others are signed out
    return Done(detail="Password changed. You've been signed out on your other devices.",
                redirect=accounts.where_to_go(user))


@router.post("/api/v1/auth/change-password", response_model=Done)
def change_customer_password(body: ChangePassword, response: Response,
                             user: AuthUser = Depends(get_current_customer)):
    """A signed-in customer changes their password."""
    return _change(user, body, response)


@router.post("/api/v1/staff/change-password", response_model=Done)
def change_staff_password(body: ChangePassword, response: Response, user: AuthUser = Depends(get_current_staff)):
    """A signed-in team member changes their password."""
    return _change(user, body, response)


# ---------- your data ----------

class DeleteAccount(BaseModel):
    password: str = Field(..., max_length=256, description="The customer's current password, to confirm.")


@router.get("/api/v1/auth/my-data", responses={200: {"description": "A JSON file with everything kept about "
                                                                    "the signed-in customer."}})
def download_my_data(request: Request, user: AuthUser = Depends(get_current_customer)):
    """Everything the system keeps about the signed-in customer: account, orders, payments, tickets,
    requests and chats, as a JSON file to download."""
    data = privacy.export_customer(user.id, request.app.state.graph)
    stamp = data["exported_at"][:10]
    name = f"my-data-{user.business_slug or 'support'}-{stamp}.json"
    return JSONResponse(content=data, headers={"Content-Disposition": f'attachment; filename="{name}"',
                                               "Cache-Control": "no-store"})


@router.post("/api/v1/auth/delete-account", response_model=Done)
def delete_my_account(body: DeleteAccount, request: Request, response: Response,
                      user: AuthUser = Depends(get_current_customer)):
    """Close the signed-in customer's account and delete their personal data, after checking their password.
    Past orders and payments stay with the business, without the customer's name or email."""
    try:
        accounts.confirm_password(user.id, body.password)
    except AccountLocked as exc:
        _locked(exc)
    except accounts.WrongPassword:
        raise HTTPException(status_code=400, detail="That password isn't right.")
    privacy.delete_customer(user.id, request.app.state.graph.checkpointer)
    response.delete_cookie(COOKIE_NAME, path="/")
    back = f"/b/{user.business_slug}" if user.business_slug else "/"
    return Done(detail=f"Your account at {user.business_name} has been deleted, with your chats, tickets and "
                       "personal details. Records of past orders and payments stay with the business, without "
                       "your name or email.", redirect=back)
