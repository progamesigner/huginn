"""The one way a document hook reaches the network."""

import asyncio
from collections.abc import Awaitable, Callable, Mapping

from httpx2 import URL, AsyncClient

from lib.egress import PinnedHTTPTransport

_LIMIT = 64 * 1024

type DocumentFetch = Callable[[str, Mapping[str, str], float], Awaitable[str]]


async def fetch(url: str, params: Mapping[str, str], seconds: float) -> str:
    """GET a public HTTPS address over a connection pinned to the checked IP."""
    async with (
        asyncio.timeout(seconds),
        AsyncClient(
            transport=PinnedHTTPTransport(url),
            trust_env=False,
            follow_redirects=False,
        ) as client,
        client.stream('GET', URL(url).copy_merge_params(dict(params))) as response,
    ):
        response.raise_for_status()
        body = bytearray()
        async for chunk in response.aiter_bytes():
            body.extend(chunk[: _LIMIT - len(body)])
            if len(body) == _LIMIT:
                break
        return body.decode('utf-8', errors='replace')
