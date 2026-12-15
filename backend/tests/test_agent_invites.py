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
