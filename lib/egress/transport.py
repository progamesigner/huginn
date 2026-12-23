import asyncio
from collections.abc import AsyncIterator, Callable
from ipaddress import ip_address
from time import monotonic
from typing import override

from httpx2 import (
    AsyncBaseTransport,
    AsyncByteStream,
    AsyncHTTPTransport,
    ConnectError,
    ConnectTimeout,
    Request,
    Response,
)

from .addresses import Resolver, is_public, resolve
from .urls import checked_url


class PinnedHTTPTransport(AsyncBaseTransport):
    """Check every request and connect only to a checked IP; never follow redirects."""

    def __init__(
        self,
        url: str,
        *,
        allow_private: bool = False,
        allow_http: bool = False,
        path_prefix: str = '/',
        resolver: Resolver = resolve,
        transport: AsyncBaseTransport | None = None,
        max_response_bytes: int | Callable[[Request], int] | None = None,
    ) -> None:
        self.max_response_bytes = max_response_bytes
        self.origin = checked_url(url, allow_http=allow_http, path_prefix=path_prefix)
        self.allow_private = allow_private
        self.allow_http = allow_http
        self.path_prefix = path_prefix
        self.resolver = resolver
        self.transport = transport or AsyncHTTPTransport()

    @override
    async def handle_async_request(self, request: Request) -> Response:
        url = checked_url(
            str(request.url),
            allow_http=self.allow_http,
            path_prefix=self.path_prefix,
        )
        if (url.scheme, url.host, url.port) != (
            self.origin.scheme,
            self.origin.host,
            self.origin.port,
        ):
            raise ValueError('request must stay on its configured origin')
        port = url.port or (443 if url.scheme == 'https' else 80)
        timeouts = request.extensions.get('timeout', {})
        budget = timeouts.get('connect')
        started = monotonic()
        async with asyncio.timeout(budget):
            addresses = await self.resolver(url.host, port)
        if not addresses or any(
            not is_public(address) and not self.allow_private for address in addresses
        ):
            raise ValueError('resolved to a forbidden address')
        # NOTE: the pool sees only the checked IP; SNI preserves hostname and certificate verification.
        headers = request.headers.copy()
        headers['host'] = url.netloc.decode('ascii')
        limit = self._limit(request)
        if limit is not None:
            headers['accept-encoding'] = 'identity'
        for index, address in enumerate(addresses):
            remaining = (
                None if budget is None else max(0.0, budget - (monotonic() - started))
            )
            if remaining == 0:
                raise ConnectTimeout('checked address connection budget exhausted')
            pinned = Request(
                request.method,
                url.copy_with(host=str(ip_address(address))),
                headers=headers,
                stream=request.stream,
                extensions={
                    **request.extensions,
                    'sni_hostname': url.host,
                    'timeout': {**timeouts, 'connect': remaining},
                },
            )
            try:
                response = await self.transport.handle_async_request(pinned)
                break
            except ConnectError, ConnectTimeout:
                if index == len(addresses) - 1:
                    raise
        else:
            raise ConnectError('no checked address connected')
        if 300 <= response.status_code < 400:
            await response.aclose()
            raise ValueError('redirects are forbidden')
        if limit is not None:
            if (
                response.headers.get('content-encoding', 'identity').strip().lower()
                != 'identity'
            ):
                await response.aclose()
                raise ValueError('response content encoding is forbidden')
            length = response.headers.get('content-length')
            if length is not None and (not length.isdecimal() or int(length) > limit):
                await response.aclose()
                raise ValueError('response byte limit exceeded')
            if not isinstance(response.stream, AsyncByteStream):
                raise ValueError('an asynchronous response stream is required')
            response.stream = _LimitedStream(response.stream, limit)
        return response

    def _limit(self, request: Request) -> int | None:
        value = self.max_response_bytes
        if value is None:
            return None
        limit = value if isinstance(value, int) else value(request)
        if limit <= 0:
            raise ValueError('response byte limit must be positive')
        return limit

    @override
    async def aclose(self) -> None:
        await self.transport.aclose()


class _LimitedStream(AsyncByteStream):
    def __init__(self, stream: AsyncByteStream, limit: int) -> None:
        self.stream = stream
        self.limit = limit
        self.closed = False

    @override
    async def __aiter__(self) -> AsyncIterator[bytes]:
        count = 0
        try:
            async for chunk in self.stream:
                count += len(chunk)
                if count > self.limit:
                    raise ValueError('response byte limit exceeded')
                yield chunk
        finally:
            await self.aclose()

    @override
    async def aclose(self) -> None:
        if not self.closed:
            self.closed = True
            await self.stream.aclose()
