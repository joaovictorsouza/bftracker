from __future__ import annotations

import json
import re
from collections.abc import Iterator

from .base import SourceError

_NEXT_RE = re.compile(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S)
_LD_RE = re.compile(r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', re.S)


def next_data(page: str) -> dict:
    match = _NEXT_RE.search(page)
    if not match:
        raise SourceError("Página mudou de formato (__NEXT_DATA__ ausente)")
    try:
        return json.loads(match.group(1))
    except ValueError as exc:
        raise SourceError("Dados da página ilegíveis") from exc


def find_key(obj, key: str, depth: int = 0):
    """Primeira ocorrência de `key` em uma estrutura aninhada."""
    if depth > 12:
        return None
    if isinstance(obj, dict):
        if key in obj:
            return obj[key]
        values = obj.values()
    elif isinstance(obj, list):
        values = obj
    else:
        return None
    for value in values:
        found = find_key(value, key, depth + 1)
        if found is not None:
            return found
    return None


def json_ld(page: str) -> Iterator[dict]:
    for raw in _LD_RE.findall(page):
        try:
            data = json.loads(raw.strip(), strict=False)
        except ValueError:
            continue
        stack = [data]
        while stack:
            item = stack.pop()
            if isinstance(item, list):
                stack.extend(item)
            elif isinstance(item, dict):
                if "@graph" in item:
                    stack.append(item["@graph"])
                yield item


def _first(value):
    if isinstance(value, list):
        return value[0] if value else ""
    return value


def _types_of(node: dict) -> set[str]:
    value = node.get("@type")
    return {str(v) for v in value} if isinstance(value, list) else {str(value)}


def _offer_price(offer: dict) -> tuple[float | None, bool]:
    """(preço, em estoque) de um nó schema.org Offer/AggregateOffer."""
    from ..core.text import parse_brl

    price = parse_brl(offer.get("price") or offer.get("lowPrice"))
    spec = offer.get("priceSpecification")
    if isinstance(spec, list):
        spec = spec[0] if spec else None
    if price is None and isinstance(spec, dict):
        price = parse_brl(spec.get("price"))
    stock = "outofstock" not in str(offer.get("availability", "")).lower().replace("_", "")
    return price, stock


def _product_record(node: dict, base_url: str) -> dict | None:
    from urllib.parse import urljoin

    offers = node.get("offers")
    items = offers if isinstance(offers, list) else [offers] if offers else []
    best = None
    for offer in items:
        if not isinstance(offer, dict):
            continue
        nested = offer.get("offers")
        for candidate in (nested if isinstance(nested, list) and nested else [offer]):
            if not isinstance(candidate, dict):
                continue
            price, stock = _offer_price(candidate)
            if price and stock and (best is None or price < best[0]):
                best = (price, candidate)
    name = str(node.get("name") or "").strip()
    if not best or not name:
        return None
    price, offer = best
    url = str(offer.get("url") or node.get("url") or "")
    image = _first(node.get("image"))
    if isinstance(image, dict):
        image = image.get("url", "")
    seller = offer.get("seller")
    return {
        "name": " ".join(name.split()),
        "price": price,
        "url": urljoin(base_url, url) if url else "",
        "image": str(image or ""),
        "sku": str(node.get("sku") or node.get("productID") or node.get("mpn") or ""),
        "seller": str(seller.get("name") or "") if isinstance(seller, dict) else "",
        "condition": "used" if "used" in str(offer.get("itemCondition", "")).lower() else "new",
    }


def ld_products(page: str, base_url: str = "") -> list[dict]:
    """Produtos com preço em JSON-LD: páginas de produto e listas (ItemList)."""
    found: dict[str, dict] = {}
    for node in json_ld(page):
        kinds = _types_of(node)
        candidates = []
        if kinds & {"Product", "ProductGroup"}:
            candidates.append(node)
        for element in node.get("itemListElement") or []:
            if isinstance(element, dict):
                inner = element.get("item") if isinstance(element.get("item"), dict) else element
                if _types_of(inner) & {"Product", "ProductGroup"}:
                    candidates.append(inner)
        for candidate in candidates:
            record = _product_record(candidate, base_url)
            if record:
                found.setdefault(record["url"] or record["name"], record)
    return list(found.values())


def microdata_products(page: str, base_url: str = "") -> list[dict]:
    """Fallback para lojas que usam microdata (itemprop) em vez de JSON-LD."""
    from urllib.parse import urljoin

    from selectolax.parser import HTMLParser

    from ..core.text import parse_brl

    tree = HTMLParser(page)
    out: list[dict] = []
    for scope in tree.css('[itemtype*="schema.org/Product"]'):
        def prop(name: str) -> str:
            node = scope.css_first(f'[itemprop="{name}"]')
            if node is None:
                return ""
            return (node.attributes.get("content") or node.attributes.get("href")
                    or node.attributes.get("src") or node.text(strip=True) or "")

        price = parse_brl(prop("price") or prop("lowPrice"))
        name = prop("name")
        if not price or not name:
            continue
        if "outofstock" in prop("availability").lower().replace("_", ""):
            continue
        url = prop("url")
        out.append({
            "name": " ".join(name.split()), "price": price,
            "url": urljoin(base_url, url) if url else "", "image": prop("image"),
            "sku": prop("sku"), "seller": "", "condition": "new",
        })
    return out


def structured_products(page: str, base_url: str = "") -> list[dict]:
    return ld_products(page, base_url) or microdata_products(page, base_url)
