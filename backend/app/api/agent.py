"""API do coletor doméstico: pega pedidos de coleta e devolve o que encontrou."""

from __future__ import annotations

from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from ..core.remote import TASK_TTL, beat_agent
from ..db import get_db
from ..models import AgentTask, ApiToken, utcnow
from ..security import hash_api_token

router = APIRouter(prefix="/api/agent", tags=["coletor"])

MAX_CLAIM = 4
RECLAIM_AFTER = timedelta(minutes=3)


def agent_token(request: Request, db: Session = Depends(get_db)) -> ApiToken:
    auth = request.headers.get("authorization") or ""
    raw = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    row = db.scalar(select(ApiToken).where(ApiToken.token_hash == hash_api_token(raw))) \
        if raw.startswith("bft_") else None
    if row is None or row.scope != "agent" or row.user is None or not row.user.is_admin:
        raise HTTPException(401, "Chave do coletor inválida ou revogada")
    row.last_used_at = utcnow()
    return row


class ClaimIn(BaseModel):
    max: int = Field(default=MAX_CLAIM, ge=1, le=MAX_CLAIM)


class ResultIn(BaseModel):
    ok: bool = True
    blocked: bool = False
    error: str = Field(default="", max_length=500)
    offers: list[dict] = Field(default_factory=list, max_length=500)
    deals: list[dict] = Field(default_factory=list, max_length=500)
    coupons: list[dict] = Field(default_factory=list, max_length=500)


@router.post("/claim")
def claim(data: ClaimIn, _: ApiToken = Depends(agent_token), db: Session = Depends(get_db)):
    now = utcnow()
    beat_agent(db)
    stale = now - RECLAIM_AFTER
    rows = db.scalars(
        select(AgentTask)
        .where(
            AgentTask.created_at > now - TASK_TTL,
            or_(AgentTask.status == "pending",
                (AgentTask.status == "claimed") & (AgentTask.claimed_at < stale)),
        )
        .order_by(AgentTask.id).limit(data.max)
    ).all()
    for task in rows:
        task.status, task.claimed_at = "claimed", now
    db.commit()
    return {"tasks": [
        {"id": t.id, "kind": t.kind, "source": t.source, "params": t.params} for t in rows
    ]}


@router.post("/tasks/{task_id}/result")
def result(
    task_id: int, data: ResultIn, _: ApiToken = Depends(agent_token),
    db: Session = Depends(get_db),
):
    task = db.get(AgentTask, task_id)
    if task is None:
        raise HTTPException(404, "Pedido não encontrado")
    if task.status == "done":
        return {"ok": True}
    task.done_at = utcnow()
    if data.ok:
        task.status = "done"
        task.result = {"offers": data.offers, "deals": data.deals, "coupons": data.coupons}
    else:
        task.status, task.error, task.blocked = "failed", data.error, data.blocked
    beat_agent(db)
    db.commit()
    return {"ok": True}
