import gzip
from collections.abc import AsyncIterator
from typing import override

import pytest
from httpx2 import AsyncByteStream, AsyncClient, MockTransport, Request, Response

from lib.egress import PinnedHTTPTransport


class Chunks(AsyncByteStream):
    def __init__(self) -> None:
        self.count = 0
        self.closed = False

    @override
    async def __aiter__(self) -> AsyncIterator[bytes]:
        for _ in range(100000):
            self.count += 1
            yield b' ' * 512

    @override
    async def aclose(self) -> None:
        self.closed = True


async def resolve(host: str, port: int) -> tuple[str, ...]:
    return ('93.184.216.34',)


async def test_body_limit_stops_stream_before_reading_whole_response() -> None:
    stream = Chunks()
    transport = PinnedHTTPTransport(
        'https://mcp.example/mcp',
        resolver=resolve,
        transport=MockTransport(lambda _: Response(200, stream=stream)),
        max_response_bytes=1024,
    )
    async with AsyncClient(transport=transport) as client:
        with pytest.raises(ValueError, match='limit'):
            await client.get('https://mcp.example/mcp')
    assert stream.count <= 3
    assert stream.closed


async def test_compression_is_rejected_before_decompression() -> None:
    seen = []

    class Encoded(Chunks):
        @override
        async def __aiter__(self) -> AsyncIterator[bytes]:
            self.count += 1
            yield gzip.compress(b' ' * 1000000)

    stream = Encoded()

    def respond(request: Request) -> Response:
        seen.append(request.headers['accept-encoding'])
        return Response(200, headers={'Content-Encoding': 'gzip'}, stream=stream)

    async with AsyncClient(
        transport=PinnedHTTPTransport(
            'https://mcp.example/mcp',
            resolver=resolve,
            transport=MockTransport(respond),
            max_response_bytes=1024,
        ),
    ) as client:
        with pytest.raises(ValueError, match='encoding'):
            await client.get('https://mcp.example/mcp')
    assert seen == ['identity']

    assert stream.count == 0
    assert stream.closed
