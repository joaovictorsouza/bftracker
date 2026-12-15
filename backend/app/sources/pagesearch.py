"""Busca em lojas que publicam dados estruturados (schema.org) nas páginas de resultado.

É o mesmo que os rastreadores de buscadores leem: JSON-LD (`ItemList`/`Product`) e microdata.
Respeita o robots.txt e usa o `User-Agent` honesto do BFTracker. Lojas que respondem 403 a
IPs de datacenter são coletadas pelo coletor doméstico (`default_route = "agent"`).
"""

from __future__ import annotations

from urllib.parse import quote, quote_plus, urlparse

from ..core import stores
from ..core.text import short_hash, slug
from .base import Fetcher, FoundOffer, SearchParams, SourceError, StoreSource
from .htmlutil import structured_products
from .storereaders import READERS

# chave -> (nome, modelo de URL de busca, condição). {q}=codificado, {slug}=com hífens
PAGE_STORES: dict[str, tuple[str, str, str]] = {
    "mercadolivre-web": ("Mercado Livre", "https://lista.mercadolivre.com.br/{slug}", "any"),
    "magalu": ("Magazine Luiza", "https://www.magazineluiza.com.br/busca/{q}/", "new"),
    "casasbahia": ("Casas Bahia", "https://www.casasbahia.com.br/{slug}/b", "new"),
    "pichau": ("Pichau", "https://www.pichau.com.br/search?q={qp}", "new"),
    "terabyte": ("Terabyte", "https://www.terabyteshop.com.br/busca?str={qp}", "new"),
    "fastshop": ("Fast Shop", "https://site.fastshop.com.br/s?q={qp}", "new"),
}


class PageSearch(StoreSource):
    default_route = "agent"
    needs_browser = True

    def __init__(self, key: str, name: str, template: str, condition: str = "new"):
        self.key = f"page:{key}"
        self.store_key = key.split("-")[0]
        self.name = f"{name} (página pública)"
        self.store_name = name
        self.template = template
        self.condition = condition
        self.covers = name
        self.used_only = False

    def url(self, query: str) -> str:
        return self.template.format(q=quote(query), qp=quote_plus(query), slug=slug(query))

    async def search(self, fetcher: Fetcher, params: SearchParams) -> list[FoundOffer]:
        page = await fetcher.get_text(self.url(params.query), robots=True)
        return self.parse(page, params, self.url(params.query))

    def parse(self, page: str, params: SearchParams, base_url: str) -> list[FoundOffer]:
        reader = READERS.get(self.store_key)
        records = (reader(page, base_url) if reader else []) or structured_products(page, base_url)
        if not records:
            raise SourceError(
                f"{self.store_name}: a página não trouxe dados estruturados de produtos"
            )
        host = urlparse(base_url).hostname or ""
        store_key, store = stores.identify(self.store_name, base_url)
        out: list[FoundOffer] = []
        for record in records:
            if not params.relevant(record["name"]):
                continue
            url = record["url"] or base_url
            known = stores.find_by_url(url)
            out.append(
                FoundOffer(
                    source=self.key,
                    external_id=record["sku"] or short_hash(url),
                    store=known.name if known else store,
                    store_key=known.key if known else store_key,
                    title=record["name"],
                    url=url,
                    price=record["price"],
                    original_price=record.get("original"),
                    installments=record.get("installments"),
                    installment_value=record.get("installment_value"),
                    image=record["image"],
                    seller=record["seller"],
                    marketplace="mercadolivre" in host,
                    condition=record["condition"] if self.condition == "any" else self.condition,
                )
            )
        return out


def page_stores() -> list[PageSearch]:
    return [PageSearch(k, n, t, c) for k, (n, t, c) in PAGE_STORES.items()]
