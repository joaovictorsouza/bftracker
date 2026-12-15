"""Coleta remota: o servidor pede, o coletor doméstico (IP residencial) executa.

Lojas e portais que recusam IP de datacenter (403, verificação anti-robô) são coletados por
um pequeno programa que roda na casa de alguém, com a mesma lógica de coleta, o mesmo limite
por domínio e o mesmo `User-Agent` honesto. O servidor só enfileira pedidos (`AgentTask`) e
junta pedidos iguais de usuários diferentes numa coleta só.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from dataclasses import asdict, fields, replace
from datetime import datetime, timedelta

from sqlalchemy import select

from ..db import session_scope
from ..models import AgentTask, Heartbeat, utcnow
from ..sources.base import (
    Blocked,
    Fetcher,
    FeedSource,
    FoundCoupon,
    FoundDeal,
    FoundOffer,
    NotConfigured,
    SearchParams,
    SourceError,
    StoreSource,
)

ONLINE_WINDOW = timedelta(seconds=150)
TASK_TTL = timedelta(minutes=10)  # pedido parado há mais que isso é descartado
STORE_REUSE = timedelta(minutes=5)  # resposta recente serve a outros usuários
WAIT_SECONDS = 80
ROUTES = {"", "server", "auto", "agent"}


# ---------- serialização ----------

def _dt(value):
    return value.isoformat() if isinstance(value, datetime) else value


def offer_to_dict(offer: FoundOffer) -> dict:
    data = asdict(offer)
    data["history"] = [[day, price] for day, price in offer.history]
    return data


def offer_from_dict(data: dict) -> FoundOffer:
    names = {f.name for f in fields(FoundOffer)}
    values = {k: v for k, v in data.items() if k in names}
    values["history"] = [(str(d), float(p)) for d, p in values.get("history") or []]
    return FoundOffer(**values)


def _from_dict(cls, data: dict):
    names = {f.name for f in fields(cls)}
    values = {k: v for k, v in data.items() if k in names}
    for key in ("published_at", "expires_at"):
        if isinstance(values.get(key), str):
            values[key] = datetime.fromisoformat(values[key])
    return cls(**values)


def deal_to_dict(deal: FoundDeal) -> dict:
    return {k: _dt(v) for k, v in asdict(deal).items()}


def coupon_to_dict(coupon: FoundCoupon) -> dict:
    return {k: _dt(v) for k, v in asdict(coupon).items()}


def deal_from_dict(data: dict) -> FoundDeal:
    return _from_dict(FoundDeal, data)


def coupon_from_dict(data: dict) -> FoundCoupon:
    return _from_dict(FoundCoupon, data)


# ---------- estado do coletor ----------

def beat_agent(db) -> None:
    now = utcnow()
    beat = db.get(Heartbeat, "agent")
    if beat is None:
        db.add(Heartbeat(name="agent", at=now))
    else:
        beat.at = now


def agent_online(db) -> bool:
    beat = db.get(Heartbeat, "agent")
    return bool(beat and utcnow() - beat.at < ONLINE_WINDOW)


# ---------- fila ----------

def task_key(kind: str, source: str, params: dict) -> str:
    digest = hashlib.sha1(json.dumps(params, sort_keys=True).encode()).hexdigest()[:16]
    return f"{kind}:{source}:{digest}"


def store_params(params: SearchParams) -> dict:
    return {
        "query": params.query, "include_used": params.include_used,
        "used_state": params.used_state, "used_region": params.used_region,
    }


async def _await_task(key: str, kind: str, source: str, params: dict, reuse: timedelta) -> dict:
    now = utcnow()
    with session_scope() as db:
        if not agent_online(db):
            raise NotConfigured(
                "Coletor doméstico offline: esta fonte precisa dele (veja Configurações → Coletor)"
            )
        recent = db.scalars(
            select(AgentTask).where(AgentTask.key == key, AgentTask.created_at > now - TASK_TTL)
            .order_by(AgentTask.id.desc())
        ).all()
        task = next(
            (t for t in recent if t.status in ("pending", "claimed")
             or (t.status == "done" and t.done_at and t.done_at > now - reuse)),
            None,
        )
        if task is None:
            task = AgentTask(key=key, kind=kind, source=source, params=params)
            db.add(task)
            db.flush()
        task_id = task.id
    deadline = time.monotonic() + WAIT_SECONDS
    while True:
        with session_scope() as db:
            task = db.get(AgentTask, task_id)
            if task is not None and task.status in ("done", "failed"):
                if task.status == "failed":
                    error = task.error or "falha no coletor doméstico"
                    raise (Blocked if task.blocked else SourceError)(error)
                return task.result
        if time.monotonic() > deadline:
            raise SourceError("O coletor doméstico não respondeu a tempo")
        await asyncio.sleep(2)


async def remote_search(source: StoreSource, params: SearchParams) -> list[FoundOffer]:
    payload = store_params(params)
    result = await _await_task(
        task_key("store", source.key, payload), "store", source.key, payload, STORE_REUSE
    )
    return [offer_from_dict(o) for o in result.get("offers", [])]


async def remote_feed(source: FeedSource) -> tuple[list[FoundDeal], list[FoundCoupon]]:
    reuse = timedelta(seconds=max(60, source.interval_seconds // 2))
    result = await _await_task(task_key("feed", source.key, {}), "feed", source.key, {}, reuse)
    return (
        [deal_from_dict(d) for d in result.get("deals", [])],
        [coupon_from_dict(c) for c in result.get("coupons", [])],
    )


# ---------- roteamento ----------

def effective_route(route: str, source) -> str:
    return route if route in ROUTES - {""} else source.default_route


# (expira em, monitorado de origem, ofertas): só serve a outro monitorado, nunca ao mesmo
_cache: dict[tuple, tuple[float, int, list[FoundOffer]]] = {}
CACHE_SECONDS = 180


async def search_routed(
    source: StoreSource, fetcher: Fetcher, params: SearchParams, route: str, cache_key: tuple,
    watch_id: int = 0,
) -> list[FoundOffer]:
    """Executa a busca onde a rota manda e reaproveita resultados iguais de outros usuários."""
    key = (source.key, route, *cache_key)
    cached = _cache.get(key)
    if cached and cached[0] > time.monotonic() and cached[1] != watch_id:
        return [replace(o) for o in cached[2]]
    if route == "agent":
        offers = await remote_search(source, params)
    else:
        try:
            offers = await source.search(fetcher, params)
        except Blocked as blocked:
            if route != "auto":
                raise
            try:
                offers = await remote_search(source, params)
            except NotConfigured:
                raise blocked from None  # sem coletor, vale o bloqueio (e o recuo)
    if len(_cache) > 200:
        _cache.clear()
    _cache[key] = (time.monotonic() + CACHE_SECONDS, watch_id, [replace(o) for o in offers])
    return offers


async def fetch_feed_routed(source: FeedSource, fetcher: Fetcher, route: str):
    if route == "agent":
        return await remote_feed(source)
    try:
        return await source.fetch(fetcher)
    except Blocked as blocked:
        if route != "auto":
            raise
        try:
            return await remote_feed(source)
        except NotConfigured:
            raise blocked from None
