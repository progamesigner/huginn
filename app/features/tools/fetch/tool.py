from typing import Annotated, override
from urllib.parse import urljoin, urlsplit

from httpx2 import AsyncClient, HTTPError, Response
from pydantic import BaseModel, Field

from app.features.agents.contracts import ToolParams, TypedTool
from app.features.tools.exceptions import ToolError
from lib.http import HTTPClientContract

from .addresses import Resolver, is_public, resolve
from .config import FetchToolConfig
from .pages import html_to_text

_MAX_REDIRECTS = 5
_HTML = frozenset({'text/html', 'application/xhtml+xml'})
_TEXT_TYPES = frozenset(
    {'application/json', 'application/xml', 'application/javascript'},
)
_HEADERS = {
    'User-Agent': 'Mozilla/5.0 (compatible; Huginn-fetch/1.0)',
    'Accept': 'text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.5',
}


class FetchParams(ToolParams):
    url: Annotated[str, Field(description='The http or https address to read')]


class _Refused(Exception):
    pass


def _is_text(mime: str) -> bool:
    return (
        mime.startswith('text/')
        or mime in _TEXT_TYPES
        or mime.endswith(('+json', '+xml'))
    )


def _peer(response: Response) -> str | None:
    stream = response.extensions.get('network_stream')
    if stream is None:
        return None
    address = stream.get_extra_info('server_addr')
    return str(address[0]) if address else None


class FetchTool(TypedTool[FetchParams]):
    name = 'fetch'
    description = (
        'Read a web page or text file over plain HTTP, without a browser.'
        ' Returns the page as text with its links. Pages that need JavaScript'
        ' or a login come back empty or partial; use a browser tool for those.'
    )
    params = FetchParams

    http: HTTPClientContract
    resolver: Resolver
    timeout: float
    max_bytes: int
    max_chars: int

    def __init__(
        self,
        http: HTTPClientContract,
        *,
        timeout: float,
        max_bytes: int,
        max_chars: int,
        resolver: Resolver = resolve,
    ) -> None:
        self.http = http
        self.resolver = resolver
        self.timeout = timeout
        self.max_bytes = max_bytes
        self.max_chars = max_chars

    @override
    async def run(self, params: FetchParams) -> str:
        url = params.url.strip()
        try:
            async with self.http.connect(headers=_HEADERS) as client:
                for _ in range(_MAX_REDIRECTS + 1):
                    await self._check(url)
                    page = await self._get(client, url)
                    if isinstance(page, str):
                        return page
                    url = page[0]
        except _Refused as refusal:
            return str(refusal)
        except HTTPError as error:
            raise ToolError(f'could not fetch {url}: {type(error).__name__}') from error
        return f'Stopped after {_MAX_REDIRECTS} redirects; last address was {url}.'

    async def _check(self, url: str) -> None:
        parts = urlsplit(url)
        if parts.scheme not in {'http', 'https'} or not parts.hostname:
            raise _Refused(f'Only http and https addresses can be fetched: {url}')
        port = parts.port or (443 if parts.scheme == 'https' else 80)
        try:
            addresses = await self.resolver(parts.hostname, port)
        except OSError as error:
            raise _Refused(f'Could not resolve {parts.hostname}.') from error
        if not addresses or not all(is_public(address) for address in addresses):
            raise _Refused(f'{parts.hostname} is not a public address.')

    async def _get(self, client: AsyncClient, url: str) -> str | tuple[str]:
        async with client.stream('GET', url, timeout=self.timeout) as response:
            # NOTE: checked again after connecting, against DNS answers that changed
            peer = _peer(response)
            if peer is not None and not is_public(peer):
                raise _Refused(f'{urlsplit(url).hostname} is not a public address.')
            if response.is_redirect and 'location' in response.headers:
                return (urljoin(url, response.headers['location']),)
            if response.status_code >= 400:
                return (
                    f'{url} answered {response.status_code} {response.reason_phrase}.'
                )

            mime = (
                response.headers.get('content-type', '').split(';')[0].strip().lower()
            )
            if mime and not _is_text(mime):
                return (
                    f'{url} is {mime}, not text. Use a browser tool, or send the file'
                    ' to the conversation instead.'
                )
            body, cut = await self._read(response)
        return self._render(
            url,
            mime,
            body.decode(response.encoding or 'utf-8', errors='replace'),
            cut,
        )

    async def _read(self, response: Response) -> tuple[bytes, bool]:
        chunks = bytearray()
        async for chunk in response.aiter_bytes():
            chunks.extend(chunk)
            if len(chunks) > self.max_bytes:
                return bytes(chunks[: self.max_bytes]), True
        return bytes(chunks), False

    def _render(self, url: str, mime: str, body: str, cut: bool) -> str:
        title = ''
        if mime in _HTML or (
            not mime and body.lstrip()[:15].lower().startswith(('<!doctype', '<html'))
        ):
            title, body = html_to_text(body, url)
        header = [f'URL: {url}'] + ([f'Title: {title}'] if title else [])
        if len(body) > self.max_chars:
            body = body[: self.max_chars]
            cut = True
        note = ['', '[truncated: the page is longer than this]'] if cut else []
        return '\n'.join([*header, '', body or '(no readable text)', *note])


def build_fetch(http: HTTPClientContract, config: BaseModel) -> FetchTool:
    if not isinstance(config, FetchToolConfig):
        raise ToolError(f'fetch requires FetchToolConfig, got {type(config).__name__}')
    return FetchTool(
        http,
        timeout=config.timeout,
        max_bytes=config.max_bytes,
        max_chars=config.max_chars,
    )
