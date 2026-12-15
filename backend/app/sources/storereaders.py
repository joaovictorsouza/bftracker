"""Leitores de páginas de busca de lojas que não publicam schema.org.

Cada leitor devolve registros no mesmo formato de `htmlutil.structured_products`, mais
`original`, `installments` e `installment_value` quando a página mostra. Os seletores vieram
de páginas reais abertas num Chrome comum; se a loja mudar o layout, o leitor devolve lista
vazia e a fonte aparece no painel como "sem dados estruturados".
"""

from __future__ import annotations

import re
from urllib.parse import urljoin

from selectolax.parser import HTMLParser, Node

from ..core.text import parse_brl


def _text(node: Node | None) -> str:
    return " ".join(node.text(separator=" ", strip=True).split()) if node else ""


def _attr(node: Node | None, name: str) -> str:
    return (node.attributes.get(name) or "") if node else ""


def pichau(page: str, base: str) -> list[dict]:
    out = []
    for card in HTMLParser(page).css('a[data-cy="list-product"]'):
        if card.css_first('p[class*="out_of_stock"]'):
            continue
        price = parse_brl(_text(card.css_first('div[class$="-price_vista"]')))
        title = _text(card.css_first('h2[class*="product_info_title"]'))
        if not price or not title:
            continue
        count = re.search(r"(\d{1,2})x", _text(card.css_first('p[class*="price_parcelado_text"]')))
        value = parse_brl(_text(card.css_first('span[class*="price_parcelado_inline"]')))
        out.append({
            "name": title, "price": price, "url": urljoin(base, _attr(card, "href")),
            "image": _attr(card.css_first('img[class*="media"]'), "src"),
            "original": parse_brl(_text(card.css_first('span[class*="strikeThrough"]'))),
            "installments": int(count.group(1)) if count else None,
            "installment_value": value, "sku": "", "seller": "", "condition": "new",
        })
    return out


def terabyte(page: str, base: str) -> list[dict]:
    out = []
    for card in HTMLParser(page).css("div.product-item"):
        if card.attributes.get("data-tss-estoque") != "1":
            continue  # esgotados ainda trazem preço no HTML
        link = card.css_first("a.product-item__name")
        price = parse_brl(_text(card.css_first(".product-item__new-price span"))) or parse_brl(
            card.attributes.get("data-tss-price")
        )
        title = _text(link.css_first("h2") if link else None)
        if not price or not title:
            continue
        spans = [_text(s) for s in card.css(".product-item__juros span")]
        count = re.search(r"(\d{1,2})x", spans[0]) if spans else None
        out.append({
            "name": title, "price": price, "url": urljoin(base, _attr(link, "href")),
            "image": _attr(card.css_first("a.product-item__image img"), "src"),
            "original": parse_brl(_text(card.css_first(".product-item__old-price del span"))),
            "installments": int(count.group(1)) if count else None,
            "installment_value": parse_brl(spans[1]) if len(spans) > 1 else None,
            "sku": card.attributes.get("data-tss-product") or "", "seller": "",
            "condition": "new",
        })
    return out


def fastshop(page: str, base: str) -> list[dict]:
    out = []
    for card in HTMLParser(page).css("[data-fs-product-card]"):
        link = card.css_first("[data-fs-product-card-title] a")
        title = _attr(link, "title") or _text(link)
        selling = card.css_first('[data-fs-price-variant="selling"] [data-testid="price-value"]')
        price = parse_brl(_text(selling))
        if not price or not title:
            continue
        out.append({
            "name": title, "price": price, "url": urljoin(base, _attr(link, "href")),
            "image": _attr(card.css_first("img[data-fs-product-card-image]"), "src"),
            "original": parse_brl(_text(card.css_first(
                '[data-fs-price-variant="listing"] [data-testid="price-value"]'))),
            "installments": None, "installment_value": None, "sku": "", "seller": "",
            "condition": "new",
        })
    return out


READERS = {"pichau": pichau, "terabyte": terabyte, "fastshop": fastshop}
