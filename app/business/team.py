"""The business's support team: owners add agents, change roles and remove access.

Rules: an owner can't remove or demote themselves, and a business always keeps at least one active
owner, so nobody can lock the business out of its own setup.
"""
from typing import List, Optional

from app.auth.service import AuthUser, create_staff
from app.database.connection import session_scope
from app.database.models import STAFF_ROLES, Customer, utcnow_naive

ROLE_LABELS = {"owner": "Owner", "staff": "Support agent"}


class TeamError(ValueError):
    """A change the rules don't allow (with a message for the owner)."""


class MemberNotFound(LookupError):
    pass


def _iso(dt):
    return dt.isoformat() + "Z" if dt else None


def _status(c: Customer) -> str:
    if c.disabled_at is not None:
        return "removed"
    return "active" if c.password_hash else "invited"     # invited = hasn't chosen a password yet


def _member(c: Customer, me: str) -> dict:
    return {"id": c.id, "name": c.name, "email": c.email, "role": c.role, "role_label": ROLE_LABELS.get(c.role, c.role),
            "active": c.disabled_at is None, "status": _status(c), "last_sign_in": _iso(c.last_login_at),
            "added": _iso(c.created_at), "is_you": c.id == me}


def list_team(owner: AuthUser) -> List[dict]:
    with session_scope() as s:
        rows = (s.query(Customer)
                .filter(Customer.business_id == owner.business_id, Customer.role.in_(STAFF_ROLES))
                .order_by(Customer.role.desc(), Customer.name).all())   # owners first
        return [_member(c, owner.id) for c in rows]


def add_member(owner: AuthUser, name: str, email: str, password: Optional[str] = None, role: str = "staff") -> dict:
    """Add someone to the team. Without a password they're invited: they choose one with an emailed link.
    Raises ValueError (bad input) or EmailTaken."""
    if role not in STAFF_ROLES:
        raise TeamError("Choose Support agent or Owner.")
    member_id = create_staff(name, email, password, business_id=owner.business_id, role=role)
    with session_scope() as s:
        return _member(s.get(Customer, member_id), owner.id)


def _load(s, owner: AuthUser, member_id: str) -> Customer:
    c = s.get(Customer, member_id)
    if c is None or c.business_id != owner.business_id or c.role not in STAFF_ROLES:
        raise MemberNotFound("Team member not found.")
    return c


def _other_active_owners(s, business_id: str, member_id: str) -> int:
    """Other owners who can actually sign in (not removed, and not an invite still waiting)."""
    return (s.query(Customer)
            .filter(Customer.business_id == business_id, Customer.role == "owner", Customer.id != member_id,
                    Customer.disabled_at.is_(None), Customer.password_hash.isnot(None)).count())


def set_role(owner: AuthUser, member_id: str, role: str) -> dict:
    if role not in STAFF_ROLES:
        raise TeamError("Choose Support agent or Owner.")
    with session_scope() as s:
        c = _load(s, owner, member_id)
        if c.id == owner.id and role != "owner":
            raise TeamError("You can't remove your own owner role. Ask another owner to do it.")
        if c.role == "owner" and role != "owner" and not _other_active_owners(s, owner.business_id, c.id):
            raise TeamError("The business needs at least one owner. Make someone else an owner first.")
        if c.role != role:
            c.role = role
            c.token_version = (c.token_version or 0) + 1   # sign them in again with the new role
        return _member(c, owner.id)


def disable(owner: AuthUser, member_id: str) -> dict:
    """Remove a member's access: they're signed out everywhere and can't sign in again."""
    with session_scope() as s:
        c = _load(s, owner, member_id)
        if c.id == owner.id:
            raise TeamError("You can't remove your own access.")
        if c.role == "owner" and not _other_active_owners(s, owner.business_id, c.id):
            raise TeamError("The business needs at least one active owner.")
        if c.disabled_at is None:
            c.disabled_at = utcnow_naive()
            c.token_version = (c.token_version or 0) + 1
        return _member(c, owner.id)


def enable(owner: AuthUser, member_id: str) -> dict:
    with session_scope() as s:
        c = _load(s, owner, member_id)
        c.disabled_at = None
        c.failed_logins, c.locked_until = 0, None
        return _member(c, owner.id)
