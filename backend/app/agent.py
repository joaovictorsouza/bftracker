"""Coletor doméstico do BFTracker.

Roda num computador com internet residencial (sua casa ou a de um amigo), pergunta ao
servidor o que precisa ser coletado, abre as páginas públicas das lojas com o mesmo cuidado
do servidor (intervalo por domínio, robots.txt, `User-Agent` honesto, sem contornar CAPTCHA)
e devolve só o resultado. Não abre porta nenhuma e não guarda senha de loja alguma.

    AGENT_SERVER_URL=https://ofertas.exemplo.com AGENT_TOKEN=bft_... python -m app.agent

As páginas de lojas que recusam robôs (`needs_browser`) abrem no Chrome instalado, numa janela
visível e com perfil próprio (veja `browser.py`); `AGENT_BROWSER=0` desliga isso. A chave também
pode vir de um arquivo (`AGENT_TOKEN_FILE`).
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal

import httpx

from pathlib import Path

from .core import matching
from .core.remote import (
    coupon_to_dict,
    deal_to_dict,
    offer_to_dict,
)
from .sources.base import Blocked, Fetcher, NotConfigured, SearchParams
from .sources.registry import feed_sources, store_sources

log = logging.getLogger("bftracker.agent")

IDLE_SECONDS = 6
CONCURRENCY = 3
TASK_TIMEOUT = 120


class Agent:
    def __init__(self, server: str, token: str, fetcher: Fetcher | None = None, client=None,
                 browser: Fetcher | None = None):
        self.server = server.rstrip("/")
        self.client = client or httpx.AsyncClient(
            base_url=self.server, timeout=30,
            headers={"Authorization": f"Bearer {token}", "X-Requested-With": "bftracker"},
        )
        self.fetcher = fetcher or Fetcher()
        # fontes marcadas com `needs_browser` usam o navegador real quando ele está ligado
        self.browser = browser
        self.stop = asyncio.Event()
        self.slots = asyncio.Semaphore(CONCURRENCY)
        self.stores = {s.key: s for s in store_sources(None)}
        self.feeds = {s.key: s for s in feed_sources(None)}

    def fetcher_for(self, source) -> Fetcher:
        if self.browser is not None and getattr(source, "needs_browser", False):
            return self.browser
        return self.fetcher

    async def execute(self, task: dict) -> dict:
        """Roda um pedido e devolve o corpo da resposta para o servidor."""
        try:
            if task["kind"] == "feed":
                source = self.feeds.get(task["source"])
                if source is None:
                    return {"ok": False, "error": f"fonte desconhecida: {task['source']}"}
                deals, coupons = await asyncio.wait_for(
                    source.fetch(self.fetcher_for(source)), TASK_TIMEOUT
                )
                return {"ok": True, "deals": [deal_to_dict(d) for d in deals],
                        "coupons": [coupon_to_dict(c) for c in coupons]}
            source = self.stores.get(task["source"])
            if source is None:
                return {"ok": False, "error": f"fonte desconhecida: {task['source']}"}
            raw = task.get("params") or {}
            criteria = matching.Criteria(query=str(raw.get("query", "")))
            params = SearchParams(
                query=criteria.query,
                include_used=bool(raw.get("include_used")),
                used_state=str(raw.get("used_state", "")),
                used_region=str(raw.get("used_region", "")),
                is_relevant=lambda title: matching.matches(title, criteria),
            )
            offers = await asyncio.wait_for(source.search(self.fetcher_for(source), params), TASK_TIMEOUT)
            return {"ok": True, "offers": [offer_to_dict(o) for o in offers]}
        except Blocked as exc:
            return {"ok": False, "blocked": True, "error": str(exc)}
        except NotConfigured as exc:
            return {"ok": False, "error": str(exc)}
        except Exception as exc:  # noqa: BLE001 - um pedido ruim não derruba o coletor
            log.warning("Pedido %s falhou: %s", task.get("source"), exc or type(exc).__name__)
            return {"ok": False, "error": str(exc) or type(exc).__name__}

    async def handle(self, task: dict) -> None:
        async with self.slots:
            body = await self.execute(task)
            log.info("%s %s: %s", task["kind"], task["source"],
                     "ok" if body["ok"] else body.get("error", "erro"))
        try:
            await self.client.post(f"/api/agent/tasks/{task['id']}/result", json=body)
        except httpx.HTTPError as exc:
            log.warning("Não consegui devolver o pedido %s: %s", task["id"], exc)

    async def run(self) -> None:
        log.info("Coletor conectado a %s (%s fontes de loja, %s de radar)",
                 self.server, len(self.stores), len(self.feeds))
        running: set[asyncio.Task] = set()
        while not self.stop.is_set():
            wait = IDLE_SECONDS
            try:
                response = await self.client.post("/api/agent/claim", json={"max": CONCURRENCY})
                if response.status_code in (401, 403):
                    log.error("O servidor recusou a chave do coletor (%s). Gere outra.",
                              response.status_code)
                    wait = 60
                else:
                    response.raise_for_status()
                    tasks = response.json().get("tasks", [])
                    for task in tasks:
                        job = asyncio.create_task(self.handle(task))
                        running.add(job)
                        job.add_done_callback(running.discard)
                    if tasks:
                        wait = 1
            except httpx.HTTPError as exc:
                log.warning("Servidor indisponível: %s", exc)
                wait = 20
            try:
                await asyncio.wait_for(self.stop.wait(), wait)
            except TimeoutError:
                pass
        await asyncio.gather(*running, return_exceptions=True)
        await self.client.aclose()
        await self.fetcher.close()
        if self.browser is not None:
            await self.browser.close()


def read_token() -> str:
    token = os.environ.get("AGENT_TOKEN", "").strip()
    path = os.environ.get("AGENT_TOKEN_FILE", "")
    if not token and path and Path(path).is_file():
        token = Path(path).read_text(encoding="utf-8").strip()
    return token


async def _main() -> None:
    server, token = os.environ.get("AGENT_SERVER_URL", ""), read_token()
    if not server or not token.startswith("bft_"):
        raise SystemExit(
            "Defina AGENT_SERVER_URL e AGENT_TOKEN (ou AGENT_TOKEN_FILE), gerados em "
            "Configurações → Coletor"
        )
    browser = None
    if os.environ.get("AGENT_BROWSER", "1") != "0":
        from .browser import BrowserFetcher

        browser = BrowserFetcher()
    agent = Agent(server, token, browser=browser)
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, agent.stop.set)
        except NotImplementedError:  # Windows: o asyncio não registra sinais; Ctrl+C basta
            pass
    try:
        await agent.run()
    except (KeyboardInterrupt, asyncio.CancelledError):
        agent.stop.set()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(_main())


if __name__ == "__main__":
    main()
