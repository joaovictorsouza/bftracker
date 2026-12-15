"""Navegador real do coletor doméstico.

Abre as páginas públicas no Chrome instalado no computador, numa janela visível e com perfil
próprio e persistente, como uma pessoa faria à mão. Não usa plugin de disfarce, não resolve
CAPTCHA, não troca de IP nem de identidade: se a loja mostrar uma verificação, o coletor
PARA de consultar aquela loja e deixa a janela aberta na verificação para a própria pessoa
resolver. Quando ela resolve, a consulta volta sozinha.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from pathlib import Path
from urllib.parse import urlparse

from .sources.base import _BLOCK_MARKERS, Blocked, Fetcher, SourceError

log = logging.getLogger("bftracker.browser")

PAUSE_SECONDS = 1800
BLOCK_URL_PARTS = ("account-verification", "captcha", "challenge", "/blocked", "verify")


def default_profile_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), ".local", "share")
    return Path(os.environ.get("AGENT_PROFILE_DIR") or Path(base) / "BFTrackerAgent" / "chrome-profile")


def has_challenge(url: str, html: str) -> bool:
    """Há uma verificação na tela que a pessoa pode resolver (e não só um 403 seco)?"""
    if any(part in url.lower() for part in BLOCK_URL_PARTS):
        return True
    sample = html[:60_000].lower() if len(html) < 120_000 else ""
    return any(marker in sample for marker in _BLOCK_MARKERS)


def looks_blocked(url: str, status: int | None, html: str) -> bool:
    if status in (401, 403, 429):
        return True
    if any(part in url.lower() for part in BLOCK_URL_PARTS):
        return True
    sample = html[:60_000].lower() if len(html) < 120_000 else ""
    return any(marker in sample for marker in _BLOCK_MARKERS)


class BrowserFetcher(Fetcher):
    """Igual ao `Fetcher`, mas `get_text` abre a página num navegador de verdade."""

    def __init__(self, profile_dir: Path | None = None, channel: str = "chrome",
                 min_delay: float = 8.0, headless: bool = False):
        super().__init__(min_delay=min_delay)
        self.profile_dir = Path(profile_dir or default_profile_dir())
        self.channel, self.headless = channel, headless
        self._pw = None
        self._context = None
        self._page = None
        self._lock = asyncio.Lock()  # uma aba, uma página por vez, como uma pessoa
        self._paused: dict[str, float] = {}

    async def _ensure(self):
        if self._context is not None:
            return
        try:
            from playwright.async_api import async_playwright
        except ImportError as exc:
            raise SourceError(
                "Instale o Playwright no coletor: pip install -r requirements-agent.txt"
            ) from exc
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        self._pw = await async_playwright().start()
        try:
            self._context = await self._pw.chromium.launch_persistent_context(
                str(self.profile_dir), channel=self.channel, headless=self.headless,
                no_viewport=True, locale="pt-BR",
            )
        except Exception as exc:  # noqa: BLE001
            await self._pw.stop()
            self._pw = None
            raise SourceError(f"Não consegui abrir o Chrome: {exc}") from exc
        self._page = self._context.pages[0] if self._context.pages else await self._context.new_page()

    async def close(self) -> None:
        if self._context is not None:
            await self._context.close()
        if self._pw is not None:
            await self._pw.stop()
        await super().close()

    async def _resolved(self, host: str) -> bool:
        """A pessoa já resolveu a verificação que deixamos aberta na janela?

        Só vale se a janela ainda está nesta loja: se já foi para outra página, não há como
        saber e a pausa segue até o fim."""
        try:
            if urlparse(self._page.url).hostname != host:
                return False
            html = await self._page.content()
            return not looks_blocked(self._page.url, 200, html)
        except Exception:  # noqa: BLE001
            return False

    async def get_text(self, url: str, *, robots: bool = False, **kwargs) -> str:
        host = urlparse(url).hostname or ""
        if robots and not await self.allowed(url, guard=kwargs.get("guard", False)):
            raise SourceError(f"{host}: o robots.txt não permite esta página")
        async with self._lock:
            await self._ensure()
            until = self._paused.get(host, 0)
            if until > time.monotonic():
                if await self._resolved(host):
                    log.info("Verificação de %s resolvida; voltando a consultar", host)
                    self._paused.pop(host, None)
                else:
                    raise Blocked(f"{host} em pausa por bloqueio; nova tentativa em breve")
            await self._wait_turn(host)
            try:
                response = await self._page.goto(url, wait_until="domcontentloaded", timeout=45_000)
                try:
                    await self._page.wait_for_load_state("networkidle", timeout=10_000)
                except Exception:  # noqa: BLE001 - páginas com rastreadores nunca "assentam"
                    pass
                html = await self._page.content()
            except Exception as exc:  # noqa: BLE001
                raise SourceError(f"Falha ao abrir {host}: {type(exc).__name__}") from exc
            status = response.status if response else None
            if looks_blocked(self._page.url, status, html):
                self._paused[host] = time.monotonic() + PAUSE_SECONDS
                if has_challenge(self._page.url, html):
                    await self._page.bring_to_front()  # a janela fica na verificação, para você
                    raise Blocked(
                        f"{host} pediu verificação: resolva na janela do coletor "
                        "(a consulta volta sozinha)"
                    )
                raise Blocked(
                    f"{host} recusou o acesso (HTTP {status}) sem verificação para resolver; "
                    "nova tentativa em 30 minutos"
                )
            if status and status >= 400:
                raise SourceError(f"{host} respondeu HTTP {status}")
            return html
