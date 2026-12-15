from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, text

from app.core import remote
from app.main import create_app
from app.sources.base import Blocked, Fetcher, SearchParams
from app.sources.pagesearch import PageSearch

from .conftest import PASSWORD

HEADERS = {"X-Requested-With": "bftracker"}


@pytest.fixture
def client():
    with TestClient(create_app(), headers=HEADERS) as c:
        yield c


def login(client, username="admin", password=PASSWORD):
    return client.post("/api/auth/login", json={"username": username, "password": password})


def make_friend(client, username="amigo", password="senha-do-amigo-1"):
    login(client)
    invite = client.post("/api/admin/invites", json={"note": "João"}).json()
    client.post("/api/auth/logout")
    accepted = client.post(
        f"/api/invites/{invite['token']}/accept", json={"username": username, "password": password}
    )
    assert accepted.status_code == 201, accepted.text
    return invite["token"]


# ---------- migração ----------

def test_migration_adds_missing_columns(tmp_path):
    from app import db as dbmod
    from app.migrate import add_missing_columns

    path = tmp_path / "old.db"
    engine = create_engine(f"sqlite:///{path}")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE users (id INTEGER PRIMARY KEY, username VARCHAR(64), "
                          "password_hash VARCHAR(255), is_admin BOOLEAN, email VARCHAR(255), "
                          "whatsapp VARCHAR(32), callmebot_key VARCHAR(64), prefs JSON, "
                          "token_version INTEGER, created_at DATETIME)"))
        conn.execute(text("INSERT INTO users (id, username, password_hash, is_admin) "
                          "VALUES (1, 'dono', 'x', 1)"))
    from app import models  # noqa: F401

    added = add_missing_columns(engine)
    assert "users.active" in added and "users.max_watches" in added
    cols = {c["name"] for c in inspect(engine).get_columns("users")}
    assert {"active", "max_watches", "min_interval_minutes"} <= cols
    with engine.connect() as conn:
        assert conn.execute(text("SELECT active FROM users")).scalar() == 1
    assert add_missing_columns(engine) == []  # idempotente
    del dbmod


# ---------- convites e multiusuário ----------

def test_invite_flow_single_use(client):
    token = make_friend(client)
    assert client.get(f"/api/invites/{token}").status_code == 404  # já usado
    assert login(client, "amigo", "senha-do-amigo-1").status_code == 200
    assert client.get("/api/admin/users").status_code == 403  # amigo não é dono
    assert client.get("/api/admin/agent").status_code == 403


def test_invite_rejects_bad_token_and_duplicate_user(client):
    assert client.get("/api/invites/inv_naoexiste").status_code == 404
    login(client)
    token = client.post("/api/admin/invites", json={}).json()["token"]
    client.post("/api/auth/logout")
    taken = client.post(f"/api/invites/{token}/accept",
                        json={"username": "ADMIN", "password": "outra-senha-123"})
    assert taken.status_code == 409
    assert client.get(f"/api/invites/{token}").status_code == 200  # convite não foi gasto


def test_friend_quota_and_interval_and_suspension(client):
    make_friend(client)
    login(client, "amigo", "senha-do-amigo-1")
    body = {"name": "PS5", "query": "ps5", "interval_minutes": 5}
    first = client.post("/api/watches", json=body)
    assert first.status_code == 201
    login(client)
    users = client.get("/api/admin/users").json()
    friend = next(u for u in users if u["username"] == "amigo")
    assert friend["min_interval_minutes"] == 15 and friend["max_watches"] == 20
    limits = client.put(f"/api/admin/users/{friend['id']}/limits",
                        json={"active": True, "max_watches": 1, "min_interval_minutes": 30})
    assert limits.status_code == 200
    login(client, "amigo", "senha-do-amigo-1")
    assert client.post("/api/watches", json=body).status_code == 400  # cota de 1
    listing = client.get("/api/watches").json()
    assert listing[0]["interval_minutes"] == 15  # o intervalo já gravado fica; novos são limitados
    login(client)
    client.put(f"/api/admin/users/{friend['id']}/limits", json={"active": False})
    assert login(client, "amigo", "senha-do-amigo-1").status_code == 401


# ---------- coletor doméstico ----------

def agent_headers(client) -> dict:
    login(client)
    token = client.post("/api/admin/agent/tokens", json={}).json()["token"]
    client.post("/api/auth/logout")
    return {"Authorization": f"Bearer {token}", **HEADERS}


def test_agent_token_scope(client):
    headers = agent_headers(client)
    plain = TestClient(client.app, headers=HEADERS)
    assert plain.post("/api/agent/claim", json={}).status_code == 401
    assert plain.post("/api/agent/claim", json={}, headers=headers).status_code == 200
    # a chave do coletor não vale como login do aplicativo
    assert plain.get("/api/me", headers=headers).status_code == 403
    login(client)
    assert client.get("/api/admin/agent").json()["online"] is True


def test_remote_search_round_trip(client):
    from app.core.remote import remote_search
    from app.sources.base import StoreSource

    class Shop(StoreSource):
        key, name = "page:magalu", "Magalu"

    headers = agent_headers(client)
    offer = {"source": "page:magalu", "external_id": "1", "store": "Magazine Luiza",
             "title": "PlayStation 5 Slim", "url": "https://x", "price": 3999.0,
             "history": [["2026-12-01", 4100.0]]}

    async def fake_agent():
        for _ in range(40):
            claimed = await asyncio.to_thread(
                lambda: client.post("/api/agent/claim", json={}, headers=headers).json())
            if claimed["tasks"]:
                task = claimed["tasks"][0]
                assert task["params"]["query"] == "ps5"
                await asyncio.to_thread(lambda: client.post(
                    f"/api/agent/tasks/{task['id']}/result",
                    json={"ok": True, "offers": [offer]}, headers=headers))
                return
            await asyncio.sleep(0.2)

    async def main():
        params = SearchParams(query="ps5")
        await asyncio.to_thread(  # o coletor se apresenta antes de haver pedidos
            lambda: client.post("/api/agent/claim", json={}, headers=headers))
        first = asyncio.create_task(remote_search(Shop(), params))
        second = asyncio.create_task(remote_search(Shop(), params))  # outro usuário, mesmo pedido
        await asyncio.sleep(0.1)
        await fake_agent()
        return await asyncio.gather(first, second)

    a, b = asyncio.run(main())
    assert a[0].price == b[0].price == 3999.0 and a[0].history == [("2026-12-01", 4100.0)]
    from app.db import session_scope
    from app.models import AgentTask

    with session_scope() as db:
        assert db.query(AgentTask).count() == 1  # as duas buscas viraram uma coleta


def test_remote_search_offline_and_blocked(client):
    from app.core.remote import remote_search
    from app.sources.base import NotConfigured, StoreSource

    class Shop(StoreSource):
        key, name = "page:magalu", "Magalu"

    with pytest.raises(NotConfigured):
        asyncio.run(remote_search(Shop(), SearchParams(query="ps5")))


def test_auto_route_falls_back_only_when_blocked(client):
    from app.core.remote import search_routed
    from app.sources.base import StoreSource

    class Blocker(StoreSource):
        key, name = "x", "X"

        async def search(self, fetcher, params):
            raise Blocked("403")

    # coletor offline: o bloqueio original é preservado (para o recuo funcionar)
    with pytest.raises(Blocked):
        asyncio.run(search_routed(Blocker(), None, SearchParams(query="a"), "auto", ("a",)))


def test_agent_execute_serializes_offers():
    from app.agent import Agent
    from app.sources.base import FoundOffer, StoreSource

    class Shop(StoreSource):
        key, name = "k", "K"

        async def search(self, fetcher, params):
            assert params.relevant("PlayStation 5 Slim")
            assert not params.relevant("Capa para PS5")
            return [FoundOffer("k", "1", "Loja", "PS5 Slim", "https://x", 10.0)]

    async def main():
        agent = Agent("https://example.org", "bft_x", fetcher=Fetcher(min_delay=0))
        agent.stores = {"k": Shop()}
        body = await agent.execute({"id": 1, "kind": "store", "source": "k",
                                    "params": {"query": "ps5"}})
        await agent.client.aclose()
        await agent.fetcher.close()
        return body

    body = asyncio.run(main())
    assert body["ok"] and body["offers"][0]["price"] == 10.0
    assert remote.offer_from_dict(json.loads(json.dumps(body["offers"][0]))).price == 10.0


# ---------- coletor genérico (dados estruturados) ----------

LIST_PAGE = """<html><script type="application/ld+json">
{"@context":"https://schema.org","@type":"ItemList","itemListElement":[
 {"@type":"ListItem","position":1,"item":{"@type":"Product","name":"Console PlayStation 5 Slim 1TB",
  "sku":"123","url":"/ps5-slim/p","image":"https://img/1.jpg",
  "offers":{"@type":"Offer","price":"3999.90","priceCurrency":"BRL",
            "availability":"https://schema.org/InStock"}}},
 {"@type":"ListItem","position":2,"item":{"@type":"Product","name":"Capa para PS5",
  "offers":{"@type":"Offer","price":"29.90"}}},
 {"@type":"ListItem","position":3,"item":{"@type":"Product","name":"PlayStation 5 Pro",
  "offers":{"@type":"Offer","price":"6999","availability":"https://schema.org/OutOfStock"}}}
]}</script></html>"""

MICRODATA_PAGE = """<div itemscope itemtype="https://schema.org/Product">
<span itemprop="name">Console PlayStation 5 Slim</span>
<a itemprop="url" href="/ps5/p">ver</a>
<div itemprop="offers" itemscope itemtype="https://schema.org/Offer">
<meta itemprop="price" content="3799.00"><link itemprop="availability" href="https://schema.org/InStock">
</div></div>"""


def test_page_search_reads_json_ld_item_list():
    from app.core import matching

    criteria = matching.Criteria("ps5")
    params = SearchParams(query="ps5", is_relevant=lambda t: matching.matches(t, criteria))
    store = PageSearch("magalu", "Magazine Luiza", "https://www.magazineluiza.com.br/busca/{q}/")
    offers = store.parse(LIST_PAGE, params, "https://www.magazineluiza.com.br/busca/ps5/")
    assert [o.price for o in offers] == [3999.9]  # acessório e item sem estoque ficam de fora
    assert offers[0].url == "https://www.magazineluiza.com.br/ps5-slim/p"
    assert offers[0].store_key == "magalu"


def test_page_search_reads_microdata_and_fails_without_data():
    from app.sources.base import SourceError

    store = PageSearch("pichau", "Pichau", "https://www.pichau.com.br/search?q={qp}")
    offers = store.parse(MICRODATA_PAGE, SearchParams(query="ps5"), "https://www.pichau.com.br/x")
    assert offers[0].price == 3799.0
    with pytest.raises(SourceError):
        store.parse("<html>nada</html>", SearchParams(query="ps5"), "https://www.pichau.com.br/x")


def test_fetcher_respects_robots_and_uses_etag():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.url.path, request.headers.get("if-none-match")))
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /privado/")
        if request.headers.get("if-none-match") == '"v1"':
            return httpx.Response(304)
        return httpx.Response(200, text="<html>ok</html>", headers={"etag": '"v1"'})

    async def main():
        async with Fetcher(min_delay=0, transport=httpx.MockTransport(handler)) as fetcher:
            first = await fetcher.get_text("https://loja.test/produto", robots=True)
            second = await fetcher.get_text("https://loja.test/produto", robots=True)
            with pytest.raises(Exception, match="robots.txt"):
                await fetcher.get_text("https://loja.test/privado/x", robots=True)
            return first, second

    first, second = asyncio.run(main())
    assert first == second == "<html>ok</html>"
    assert ("/produto", '"v1"') in calls  # segunda leitura foi condicional
    assert sum(1 for path, _ in calls if path == "/robots.txt") == 1  # robots.txt em cache


def test_browser_block_detection_and_routing():
    from app.agent import Agent
    from app.browser import looks_blocked
    from app.sources.olx import Olx
    from app.sources.kabum import Kabum

    assert looks_blocked("https://x/y", 403, "")
    assert looks_blocked("https://www.mercadolivre.com.br/gz/account-verification?go=x", 200, "")
    assert looks_blocked("https://x/y", 200, "<title>Just a moment...</title>")
    assert not looks_blocked("https://x/y", 200, "<html>produtos</html>")

    async def main():
        marker = object()
        agent = Agent("https://example.org", "bft_x", fetcher=Fetcher(min_delay=0),
                      browser=marker)  # type: ignore[arg-type]
        try:
            assert agent.fetcher_for(Olx()) is marker  # loja que recusa robôs: navegador
            assert agent.fetcher_for(Kabum()) is agent.fetcher  # API pública: HTTP simples
        finally:
            agent.browser = None
            await agent.client.aclose()
            await agent.fetcher.close()

    asyncio.run(main())


PICHAU = """<a data-cy="list-product" href="/console-ps5-slim"><div class="mui-1-product_item">
<img class="mui-rfxowm-media" src="https://media.pichau.com.br/a.jpg">
<h2 class="mui-7-product_info_title-x">Console PlayStation 5 Slim</h2>
<span class="mui-3-strikeThrough">R$&nbsp;4.999,00</span>
<div class="mui-12-price_vista">R$&nbsp;3.999,90</div>
<p class="mui-1-price_parcelado_text">Em até 10x de<span class="mui-e-price_parcelado_inline"> R$&nbsp;439,99</span></p>
</div></a>
<a data-cy="list-product" href="/esgotado"><h2 class="x-product_info_title">PS5 Pro</h2>
<p class="x-out_of_stock">Esgotado</p></a>"""

TERABYTE = """<div class="product-item" data-tss-product="1" data-tss-price="3899.99" data-tss-estoque="1">
<a href="/produto/1/ps5" class="product-item__image"><img src="https://img/x.jpg"></a>
<a class="product-item__name" href="/produto/1/ps5"><h2>Console PS5 Slim 1TB</h2></a>
<div class="product-item__old-price"><del>De: <span>R$ 4.500,00</span></del></div>
<div class="product-item__new-price"><span>R$ 3.899,99</span></div>
<div class="product-item__juros"><span>12x</span><small> de </small><span>R$ 391,00</span></div></div>
<div class="product-item" data-tss-product="2" data-tss-price="100" data-tss-estoque="0">
<a class="product-item__name" href="/produto/2/x"><h2>Esgotado</h2></a></div>"""

FASTSHOP = """<article data-fs-product-card="true"><img data-fs-product-card-image="true" src="https://i/x.jpg">
<h2 data-fs-product-card-title="true"><a title="Cafeteira Nespresso" href="/cafeteira_prd/p"><p>x</p></a></h2>
<span data-fs-price-variant="selling"><span data-testid="price-value">R$&nbsp;419,00</span></span>
<span data-fs-price-variant="listing"><span data-testid="price-value">R$&nbsp;624,41</span></span></article>"""


def test_store_readers_for_pichau_terabyte_fastshop():
    from app.sources.pagesearch import page_stores

    stores = {s.store_key: s for s in page_stores()}
    params = SearchParams(query="x")
    pichau = stores["pichau"].parse(PICHAU, params, "https://www.pichau.com.br/search?q=ps5")
    assert [(o.price, o.original_price, o.installments) for o in pichau] == [
        (3999.9, 4999.0, 10)]
    assert pichau[0].url == "https://www.pichau.com.br/console-ps5-slim"
    terabyte = stores["terabyte"].parse(TERABYTE, params, "https://www.terabyteshop.com.br/busca")
    assert [(o.price, o.installments, o.installment_value) for o in terabyte] == [
        (3899.99, 12, 391.0)]  # o item esgotado não entra
    fast = stores["fastshop"].parse(FASTSHOP, params, "https://site.fastshop.com.br/s?q=x")
    assert fast[0].price == 419.0 and fast[0].original_price == 624.41
    assert fast[0].url == "https://site.fastshop.com.br/cafeteira_prd/p"


def test_browser_pause_only_lifts_when_window_still_on_that_store():
    from app.browser import BrowserFetcher

    class Page:
        def __init__(self, url, html):
            self.url, self._html = url, html

        async def content(self):
            return self._html

    async def main():
        browser = BrowserFetcher(min_delay=0)
        browser._page = Page("https://outra.loja/x", "<html>ok</html>")
        assert not await browser._resolved("loja.test")  # janela noutra loja: segue pausada
        browser._page = Page("https://loja.test/busca", "<html>ok</html>")
        assert await browser._resolved("loja.test")
        browser._page = Page("https://loja.test/busca", "<title>Just a moment</title>")
        assert not await browser._resolved("loja.test")
        await browser.client.aclose()

    asyncio.run(main())
