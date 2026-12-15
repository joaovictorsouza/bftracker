"""Monta a lista de fontes ativas a partir da configuração atual."""

from __future__ import annotations

from sqlalchemy.orm import Session

from ..core.appsettings import get_json, get_value
from .amazon import Amazon
from .base import FeedSource, StoreSource
from .comparators import Buscape, Zoom
from .feeds import (
    PROMOBIT_PAGES,
    RSS_FEEDS,
    TELEGRAM_CHANNELS,
    Promobit,
    RssFeed,
    TelegramChannel,
)
from .gatry import GatryFeed, GatrySearch
from .imap_alerts import ImapAlertsFeed
from .kabum import Kabum
from .mercadolivre import MercadoLivre
from .olx import Olx
from .pagesearch import page_stores
from .pelando import (
    PELANDO_COUPON_STORES,
    PELANDO_DEAL_PAGES,
    PelandoCoupons,
    PelandoDeals,
)
from .vtex import DEFAULT_VTEX, Vtex
from .websearch import WebSearchStore
from .x_twitter import XTwitterAccountsFeed, XTwitterWatchesFeed


# Fontes que exigem chave de API ou login numa plataforma. O BFTracker funciona sem elas e
# só as mostra quando alguém já cadastrou a credencial correspondente.
_KEYED = {
    "search": ("serper_api_key", "brave_api_key"),
    "ml": ("ml_client_id",),
    "x": ("x_bearer_token", "x_api_key", "x_rss_search_url"),
    "imap": ("imap_host",),
}


def keyed(db: Session | None, group: str) -> bool:
    return db is not None and any(get_value(db, k) for k in _KEYED[group])


def store_sources(db: Session | None = None) -> list[StoreSource]:
    """`db=None` lista só as fontes embutidas (é o que o coletor doméstico conhece)."""
    sources: list[StoreSource] = [Zoom(), Buscape(), GatrySearch(), Amazon(), Kabum(), Olx()]
    sources += page_stores()
    if keyed(db, "search"):
        sources.append(WebSearchStore())
    if keyed(db, "ml"):
        sources.append(MercadoLivre())
    sources += [Vtex(key, name, url, cond) for key, (name, url, cond) in DEFAULT_VTEX.items()]
    for custom in (get_json(db, "custom_vtex", []) if db is not None else []):
        sources.append(
            Vtex(custom["key"], custom["name"], custom["url"], guard=True)
        )
    return sources


def feed_sources(db: Session | None = None) -> list[FeedSource]:
    sources: list[FeedSource] = [Promobit(*page) for page in PROMOBIT_PAGES]
    sources += [PelandoDeals(*page) for page in PELANDO_DEAL_PAGES]
    sources += [PelandoCoupons(*store) for store in PELANDO_COUPON_STORES]
    sources.append(GatryFeed())
    if keyed(db, "x"):
        sources.append(XTwitterWatchesFeed())
        sources.append(XTwitterAccountsFeed())
    if keyed(db, "imap"):
        sources.append(ImapAlertsFeed())
    sources += [TelegramChannel(c, n) for c, n in TELEGRAM_CHANNELS.items()]
    sources += [RssFeed(k, n, u) for k, (n, u) in RSS_FEEDS.items()]
    if db is None:
        return sources
    for channel in get_json(db, "custom_telegram", []):
        sources.append(TelegramChannel(channel["channel"], channel.get("name", "")))
    for feed in get_json(db, "custom_rss", []):
        sources.append(RssFeed(feed["key"], feed["name"], feed["url"], guard=True))
    return sources
