"""Convites: o dono gera um link de uso único e o amigo cria a própria conta."""

from __future__ import annotations

import hashlib
import secrets
from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..core.radar import default_interests
from ..db import get_db
from ..models import Invite, User, utcnow
from ..schemas import InviteAcceptIn
from ..security import client_ip, hash_password, limiter, set_session_cookie
from .auth import user_dict

router = APIRouter(prefix="/api/invites", tags=["convites"])

INVITE_DAYS = 7


def hash_invite(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def new_invite_token() -> tuple[str, str]:
    raw = f"inv_{secrets.token_urlsafe(24)}"
    return raw, hash_invite(raw)


def _valid(db: Session, token: str) -> Invite:
    invite = db.scalar(select(Invite).where(Invite.token_hash == hash_invite(token)))
    if invite is None or invite.used_at is not None or invite.expires_at < utcnow():
        raise HTTPException(404, "Convite inválido, usado ou expirado")
    return invite


@router.get("/{token}")
def check(token: str, request: Request, db: Session = Depends(get_db)):
    key = f"invite:{client_ip(request)}"
    limiter.check(key)
    try:
        invite = _valid(db, token)
    except HTTPException:
        limiter.fail(key)
        raise
    return {"ok": True, "note": invite.note}


@router.post("/{token}/accept", status_code=201)
def accept(
    token: str, data: InviteAcceptIn, request: Request, response: Response,
    db: Session = Depends(get_db),
):
    key = f"invite:{client_ip(request)}"
    limiter.check(key)
    try:
        invite = _valid(db, token)
    except HTTPException:
        limiter.fail(key)
        raise
    taken = db.scalar(select(func.count(User.id)).where(
        func.lower(User.username) == data.username.lower()))
    if taken:
        raise HTTPException(409, "Esse nome de usuário já existe")
    user = User(username=data.username, password_hash=hash_password(data.password),
                is_admin=False, email=data.email.strip(), prefs={})
    db.add(user)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "Esse nome de usuário já existe") from None
    default_interests(db, user)
    invite.used_at, invite.used_by = utcnow(), user.id
    db.commit()
    set_session_cookie(response, request, user)
    return user_dict(user)


def expiry():
    return utcnow() + timedelta(days=INVITE_DAYS)
