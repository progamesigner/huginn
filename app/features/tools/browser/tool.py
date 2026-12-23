from typing import Annotated, Literal, override
from urllib.parse import urlsplit

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page
from pydantic import BaseModel, Field, SecretStr

from app.features.agents.contracts import ToolParams, TypedTool
from app.features.agents.entities import TurnScope
from app.features.tools.exceptions import ToolError
from app.features.tools.fetch.pages import html_to_text

from .config import BrowserToolConfig
from .sessions import BrowserSessions, SessionKey

_MAX_ELEMENTS = 150
_REF = 'data-huginn-ref'
_MISSING = 'No element [{ref}] on this page; call elements again.'
# NOTE: tags what a reader could act on, so later actions name it by number
_ELEMENTS = """(limit) => {
  const selector = 'a[href],button,input:not([type=hidden]),select,textarea,summary,'
    + '[role=button],[role=link],[role=checkbox],[role=tab],[role=menuitem],'
    + '[contenteditable=true]';
  document.querySelectorAll('[data-huginn-ref]')
    .forEach((element) => element.removeAttribute('data-huginn-ref'));
  const lines = [];
  for (const element of document.querySelectorAll(selector)) {
    const box = element.getBoundingClientRect();
    const style = getComputedStyle(element);
    if (!box.width || !box.height || style.visibility === 'hidden') continue;
    const ref = lines.length + 1;
    element.setAttribute('data-huginn-ref', String(ref));
    const tag = element.tagName.toLowerCase();
    const kind = element.getAttribute('role')
      || (tag === 'a' ? 'link' : tag === 'input' ? (element.type || 'text') : tag);
    const name = (element.getAttribute('aria-label') || element.innerText
      || element.placeholder || element.title || element.name || '')
      .replace(/\\s+/g, ' ').trim().slice(0, 80);
    let detail = '';
    if (tag === 'a') detail = ' -> ' + element.href;
    else if (element.value && element.type !== 'password') {
      detail = ' value: ' + String(element.value).slice(0, 40);
    }
    lines.push(`[${ref}] ${kind} "${name}"${detail}`);
    if (lines.length >= limit) break;
  }
  return lines;
}"""


class BrowserParams(ToolParams):
    action: Annotated[
        Literal['open', 'read', 'elements', 'click', 'type', 'back'],
        Field(
            description=(
                'open: go to url and read it. read: the current page as text.'
                ' elements: number the links, buttons and fields on the page.'
                ' click: click element ref. type: fill element ref with text.'
                ' back: go to the previous page.'
            ),
        ),
    ]
    url: Annotated[str | None, Field(description='The address for open')] = None
    ref: Annotated[
        int | None,
        Field(ge=1, description='An element number from the last elements call'),
    ] = None
    text: Annotated[str | None, Field(description='What type enters')] = None
    submit: Annotated[
        bool,
        Field(description='Press Enter after typing'),
    ] = False


class BrowserTool(TypedTool[BrowserParams]):
    name = 'browser'
    description = (
        'Use a real web browser for pages that need JavaScript or interaction.'
        ' The page stays open between calls in this conversation. Call elements'
        ' before click or type, and again after the page changes. Public pages only;'
        ' it never signs in. Prefer fetch for plain pages, it is faster.'
    )
    params = BrowserParams

    sessions: BrowserSessions
    endpoint: SecretStr
    key: SessionKey
    timeout: float
    idle: float
    max_chars: int

    def __init__(
        self,
        sessions: BrowserSessions,
        endpoint: SecretStr,
        key: SessionKey,
        *,
        timeout: float,
        idle: float,
        max_chars: int,
    ) -> None:
        self.sessions = sessions
        self.endpoint = endpoint
        self.key = key
        self.timeout = timeout
        self.idle = idle
        self.max_chars = max_chars

    @override
    async def run(self, params: BrowserParams) -> str:
        try:
            async with self.sessions.page(
                self.endpoint.get_secret_value(),
                self.key,
                self.idle,
            ) as page:
                page.set_default_timeout(self.timeout * 1000)
                return await self._act(page, params)
        except PlaywrightError as error:
            # NOTE: the first line names the failure; the rest is Playwright's call log
            return f'The browser could not do that: {error.message.splitlines()[0]}'

    async def _act(self, page: Page, params: BrowserParams) -> str:
        match params.action:
            case 'open':
                if not params.url:
                    return 'open needs a url.'
                web = urlsplit(params.url).scheme in {'http', 'https'}
                if not web or not await self.sessions.allowed(params.url):
                    return f'{params.url} is not a public http or https address.'
                response = await page.goto(params.url, wait_until='domcontentloaded')
                if response is not None and response.status >= 400:
                    return f'{page.url} answered {response.status}.\n\n{await self._read(page)}'
                return await self._read(page)
            case 'read':
                return await self._read(page)
            case 'elements':
                lines = await page.evaluate(_ELEMENTS, _MAX_ELEMENTS)
                head = f'URL: {page.url}'
                return (
                    '\n'.join([head, '', *lines])
                    if lines
                    else f'{head}\n\nNo elements.'
                )
            case 'click':
                if params.ref is None:
                    return 'click needs a ref from elements.'
                element = page.locator(f'[{_REF}="{params.ref}"]')
                if not await element.count():
                    return _MISSING.format(ref=params.ref)
                await element.click()
                return await self._settled(page, f'Clicked [{params.ref}].')
            case 'type':
                if params.ref is None or params.text is None:
                    return 'type needs a ref from elements and text.'
                field = page.locator(f'[{_REF}="{params.ref}"]')
                if not await field.count():
                    return _MISSING.format(ref=params.ref)
                await field.fill(params.text)
                if params.submit:
                    await field.press('Enter')
                return await self._settled(page, f'Typed into [{params.ref}].')
            case 'back':
                await page.go_back(wait_until='commit')
                return await self._settled(page, 'Went back.')

    async def _settled(self, page: Page, done: str) -> str:
        # NOTE: a click may or may not navigate; give it a moment either way
        try:
            await page.wait_for_load_state('domcontentloaded', timeout=3000)
        except PlaywrightError:
            pass
        return f'{done} Now at {page.url} ({await page.title()}). Use read or elements.'

    async def _read(self, page: Page) -> str:
        title, text = html_to_text(await page.content(), page.url)
        cut = len(text) > self.max_chars
        lines = [f'URL: {page.url}', *([f'Title: {title}'] if title else []), '']
        lines.append(text[: self.max_chars] or '(no readable text)')
        if cut:
            lines.extend(['', '[truncated: the page is longer than this]'])
        return '\n'.join(lines)


def build_browser(
    sessions: BrowserSessions,
    config: BaseModel,
    scope: TurnScope,
) -> BrowserTool:
    if not isinstance(config, BrowserToolConfig):
        raise ToolError(
            f'browser requires BrowserToolConfig, got {type(config).__name__}',
        )
    return BrowserTool(
        sessions,
        config.endpoint,
        (scope.channel, scope.chat, scope.thread_key, scope.agent),
        timeout=config.timeout,
        idle=config.idle,
        max_chars=config.max_chars,
    )
