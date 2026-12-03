import asyncio
import time
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from playwright.async_api import (
    Browser,
    BrowserContext,
    Page,
    Playwright,
    Route,
    WebSocketRoute,
    async_playwright,
)
from playwright.async_api import Error as PlaywrightError

from app.features.tools.fetch.addresses import Resolver, is_public, resolve

type SessionKey = tuple[str, ...]

_LOCAL_SCHEMES = frozenset({'about', 'blob', 'data'})
_PORTS = {'http': 80, 'https': 443, 'ws': 80, 'wss': 443}


@dataclass
class _Session:
    context: BrowserContext
    page: Page
    used: float
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class BrowserSessions:
    """One browser context per conversation, shared by every turn of it."""

    resolver: Resolver
    clock: Callable[[], float]
    playwright: Playwright | None
    browsers: dict[str, Browser]
    sessions: dict[SessionKey, _Session]
    lock: asyncio.Lock

    def __init__(
        self,
        resolver: Resolver = resolve,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.resolver = resolver
        self.clock = clock
        self.playwright = None
        self.browsers = {}
        self.sessions = {}
        self.lock = asyncio.Lock()

    @asynccontextmanager
    async def page(
        self,
        endpoint: str,
        key: SessionKey,
        idle: float,
    ) -> AsyncGenerator[Page]:
        session = await self._session(endpoint, key, idle)
        async with session.lock:
            try:
                yield session.page
            finally:
                session.used = self.clock()

    async def dispose(self) -> None:
        async with self.lock:
            for key in list(self.sessions):
                await self._close(key)
            for browser in self.browsers.values():
                with suppress(PlaywrightError):
                    await browser.close()
            self.browsers.clear()
            if self.playwright is not None:
                await self.playwright.stop()
                self.playwright = None

    async def allowed(self, url: str) -> bool:
        parts = urlsplit(url)
        if parts.scheme in _LOCAL_SCHEMES:
            return True
        if parts.scheme not in _PORTS or not parts.hostname:
            return False
        try:
            addresses = await self.resolver(
                parts.hostname,
                parts.port or _PORTS[parts.scheme],
            )
        except OSError:
            return False
        return bool(addresses) and all(is_public(address) for address in addresses)

    async def _session(self, endpoint: str, key: SessionKey, idle: float) -> _Session:
        async with self.lock:
            await self._sweep(idle)
            session = self.sessions.get(key)
            if session is not None and not session.page.is_closed():
                session.used = self.clock()
                return session

            browser = await self._browser(endpoint)
            # NOTE: service workers would fetch around the request guard
            context = await browser.new_context(service_workers='block')
            await context.route('**/*', self._guard)
            await context.route_web_socket('**/*', self._guard_socket)
            session = _Session(context, await context.new_page(), self.clock())
            self.sessions[key] = session
            return session

    async def _browser(self, endpoint: str) -> Browser:
        browser = self.browsers.get(endpoint)
        if browser is not None and browser.is_connected():
            return browser
        if self.playwright is None:
            self.playwright = await async_playwright().start()
        browser = await self.playwright.chromium.connect_over_cdp(endpoint)
        self.browsers[endpoint] = browser
        return browser

    async def _guard(self, route: Route) -> None:
        if await self.allowed(route.request.url):
            await route.continue_()
        else:
            await route.abort('blockedbyclient')

    async def _guard_socket(self, socket: WebSocketRoute) -> None:
        if await self.allowed(socket.url):
            socket.connect_to_server()
        else:
            await socket.close()

    async def _sweep(self, idle: float) -> None:
        cutoff = self.clock() - idle
        for key, session in list(self.sessions.items()):
            if session.used < cutoff and not session.lock.locked():
                await self._close(key)

    async def _close(self, key: SessionKey) -> None:
        session = self.sessions.pop(key)
        with suppress(PlaywrightError):
            await session.context.close()
