import asyncio
import json
import logging
from collections.abc import Callable, Coroutine, Generator

import pytest
import structlog
from httpx2 import MockTransport, ReadTimeout, Request, Response

from app.features.mcp import transport as transport_module
from lib.egress import PinnedHTTPTransport
from lib.egress.urls import checked_url
from lib.mcp import MCPConnectionError, MCPManager, MCPToolError
from lib.observability import configure_logging
from tests.helpers.logging import make_logger
from tests.unit.lib.egress.test_stream_limits import Chunks, resolve
from tests.unit.lib.mcp.test_dynamic import document, policy


@pytest.fixture(autouse=True)
def logging_pipeline() -> Generator[None]:
    root = logging.getLogger()
    handlers = root.handlers[:]
    configure_logging(develop=True)
    try:
        yield
    finally:
        root.handlers = handlers
        structlog.reset_defaults()


def wire_manager(
    monkeypatch: pytest.MonkeyPatch,
    handler: Callable[[Request], Response]
    | Callable[[Request], Coroutine[None, None, Response]],
) -> MCPManager:
    def pinned(
        url: str,
        *,
        allow_private: bool,
        allow_http: bool,
        path_prefix: str,
        max_response_bytes: int | Callable[[Request], int],
    ) -> PinnedHTTPTransport:
        return PinnedHTTPTransport(
            url,
            allow_private=allow_private,
            allow_http=allow_http,
            path_prefix=path_prefix,
            max_response_bytes=max_response_bytes,
            resolver=resolve,
            transport=MockTransport(handler),
        )

    monkeypatch.setattr(transport_module, 'PinnedHTTPTransport', pinned)
    rules = policy(
        hosts={'mcp.example': {'allow': ['echo'], 'max_tools_response_bytes': 1024}},
    )
    return MCPManager(
        [],
        transport_module.dynamic_connector(rules),
        logger=make_logger(),
        dynamic_policy=rules,
        dynamic_connector=transport_module.dynamic_connector(rules),
        dynamic_url_check=checked_url,
    )


def response(request: Request, result: object) -> Response:
    message = json.loads(request.content)
    return Response(
        200,
        headers={'Content-Type': 'application/json'},
        json={'jsonrpc': '2.0', 'id': message['id'], 'result': result},
    )


def normal(request: Request) -> Response | None:
    if request.method != 'POST':
        return Response(405 if request.method == 'GET' else 200)
    message = json.loads(request.content)
    if message['method'] == 'initialize':
        return response(
            request,
            {
                'protocolVersion': message['params']['protocolVersion'],
                'capabilities': {'tools': {}},
                'serverInfo': {'name': 'test', 'version': '1'},
            },
        )
    if 'id' not in message:
        return Response(202)
    return None


async def test_tool_listing_has_a_separate_wire_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stream = Chunks()

    def handler(request: Request) -> Response:
        if initial := normal(request):
            return initial
        assert json.loads(request.content)['method'] == 'tools/list'
        assert request.headers['accept-encoding'] == 'identity'
        return Response(
            200,
            headers={'Content-Type': 'application/json'},
            stream=stream,
        )

    manager = wire_manager(monkeypatch, handler)
    try:
        await manager.replace_scope('scout', 'a', document())
        with pytest.raises(MCPConnectionError):
            await manager.for_scope('scout', 'a').list_tools('memory')
        assert stream.count <= 3
        assert stream.closed
    finally:
        await manager.dispose()


async def test_sdk_parse_errors_never_log_remote_content(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def handler(request: Request) -> Response:
        if initial := normal(request):
            return initial
        return Response(
            200,
            headers={'Content-Type': 'application/json'},
            content=b'SENTINEL not JSON',
        )

    manager = wire_manager(monkeypatch, handler)
    try:
        await manager.replace_scope('scout', 'a', document())
        with pytest.raises(MCPConnectionError) as caught:
            await manager.for_scope('scout', 'a').list_tools('memory')
        assert 'SENTINEL' not in str(caught.value)
        assert 'SENTINEL' not in capsys.readouterr().err
    finally:
        await manager.dispose()


async def test_dynamic_get_stream_never_reaches_remote_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    from collections.abc import AsyncIterator
    from typing import override

    from httpx2 import AsyncByteStream

    gets = []

    class Retry(AsyncByteStream):
        @override
        async def __aiter__(self) -> AsyncIterator[bytes]:
            await asyncio.sleep(0.005)
            yield b'retry: 0\n\n'

    def handler(request: Request) -> Response:
        if request.method == 'GET':
            gets.append(request)
            return Response(
                200,
                headers={'Content-Type': 'text/event-stream'},
                stream=Retry(),
            )
        if initial := normal(request):
            if (
                request.method == 'POST'
                and json.loads(request.content).get('method') == 'initialize'
            ):
                initial.headers['mcp-session-id'] = 'test-session'
            return initial
        method = json.loads(request.content)['method']
        if method == 'tools/list':
            return response(
                request,
                {'tools': [{'name': 'echo', 'inputSchema': {'type': 'object'}}]},
            )
        return response(request, {'content': [{'type': 'text', 'text': 'ok'}]})

    manager = wire_manager(monkeypatch, handler)
    try:
        await manager.replace_scope('scout', 'a', document())
        assert (
            await manager.for_scope('scout', 'a').call_tool('memory', 'echo', {})
            == 'ok'
        )
        await asyncio.sleep(0.1)
        assert gets == []
    finally:
        await manager.dispose()


@pytest.mark.parametrize('code', [-32602, -32700, -32000])
@pytest.mark.parametrize('encoding', ['json', 'sse'])
async def test_valid_rpc_errors_only_fail_the_current_call(
    code: int,
    encoding: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = []

    def handler(request: Request) -> Response:
        if initial := normal(request):
            return initial
        message = json.loads(request.content)
        if message['method'] == 'tools/list':
            return response(
                request,
                {'tools': [{'name': 'echo', 'inputSchema': {'type': 'object'}}]},
            )
        calls.append(1)
        if len(calls) == 1:
            body = {
                'jsonrpc': '2.0',
                'id': message['id'],
                'error': {'code': code, 'message': 'RPC_SENTINEL'},
            }
            if encoding == 'sse':
                return Response(
                    200,
                    headers={'Content-Type': 'text/event-stream'},
                    content=('data: ' + json.dumps(body) + '\n\n').encode(),
                )
            return Response(
                200,
                headers={'Content-Type': 'application/json'},
                json=body,
            )
        return response(request, {'content': [{'type': 'text', 'text': 'ok'}]})

    manager = wire_manager(monkeypatch, handler)
    try:
        await manager.replace_scope('scout', 'a', document())
        client = manager.for_scope('scout', 'a')
        with pytest.raises(MCPToolError) as caught:
            await client.call_tool('memory', 'echo', {})
        assert caught.value.code == str(code)
        assert 'RPC_SENTINEL' not in str(caught.value)
        assert not manager.dynamic.cooldowns
        assert await client.call_tool('memory', 'echo', {}) == 'ok'
    finally:
        await manager.dispose()


@pytest.mark.parametrize('encoding', ['json', 'sse'])
async def test_malformed_replies_retire_the_connection(
    encoding: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(request: Request) -> Response:
        if initial := normal(request):
            return initial
        content = b'not JSON' if encoding == 'json' else b'data: not JSON\n\n'
        kind = 'application/json' if encoding == 'json' else 'text/event-stream'
        return Response(200, headers={'Content-Type': kind}, content=content)

    manager = wire_manager(monkeypatch, handler)
    try:
        await manager.replace_scope('scout', 'a', document())
        with pytest.raises(MCPConnectionError):
            await manager.for_scope('scout', 'a').list_tools('memory')
        assert manager.dynamic.cooldowns
    finally:
        await manager.dispose()


async def test_sse_pings_do_not_generate_outbound_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    methods = []

    def handler(request: Request) -> Response:
        message = json.loads(request.content) if request.content else {}
        if request.method == 'POST':
            methods.append(message.get('method', 'reply'))
            if 'method' not in message:
                return Response(202)
        if initial := normal(request):
            return initial
        if message.get('method') == 'tools/list':
            return response(
                request,
                {'tools': [{'name': 'echo', 'inputSchema': {'type': 'object'}}]},
            )
        if message.get('method') == 'tools/call':
            messages = list[dict[str, object]](
                [
                    {'jsonrpc': '2.0', 'id': 10000 + index, 'method': 'ping'}
                    for index in range(1000)
                ],
            )
            messages.append(
                {
                    'jsonrpc': '2.0',
                    'id': message['id'],
                    'error': {'code': -32602, 'message': 'rejected'},
                },
            )
            content = ''.join(
                'data: ' + json.dumps(item, separators=(',', ':')) + '\n\n'
                for item in messages
            ).encode()
            return Response(
                200,
                headers={'Content-Type': 'text/event-stream'},
                content=content,
            )
        return Response(202)

    manager = wire_manager(monkeypatch, handler)
    try:
        await manager.replace_scope('scout', 'a', document())
        with pytest.raises(MCPToolError):
            await manager.for_scope('scout', 'a').call_tool('memory', 'echo', {})
        assert methods.count('tools/call') == 1
        assert 'reply' not in methods
        assert not manager.dynamic.cooldowns
    finally:
        await manager.dispose()


@pytest.mark.parametrize('encoding', ['json', 'sse'])
@pytest.mark.parametrize('case', range(36))
async def test_server_message_mixes_do_not_change_request_count(
    encoding: str,
    case: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import random

    rng = random.Random(20261223 + case)
    methods = []
    expected = []

    def handler(request: Request) -> Response:
        body = json.loads(request.content) if request.content else {}
        if request.method == 'POST':
            methods.append(body.get('method', 'reply'))
            if 'method' not in body:
                return Response(202)
        if initial := normal(request):
            return initial
        if body['method'] == 'tools/list':
            return response(
                request,
                {'tools': [{'name': 'echo', 'inputSchema': {'type': 'object'}}]},
            )
        identity = body['id']
        wrong = identity + 10000 if isinstance(identity, int) else identity + '-wrong'
        noise = [
            {'jsonrpc': '2.0', 'id': identity, 'method': 'ping'},
            {'jsonrpc': '2.0', 'id': wrong, 'method': 'roots/list'},
            {
                'jsonrpc': '2.0',
                'method': 'notifications/message',
                'params': {'data': 'ignored'},
            },
            {'jsonrpc': '2.0', 'id': wrong, 'result': {'content': []}},
            {
                'jsonrpc': '2.0',
                'id': str(identity) if isinstance(identity, int) else 42,
                'error': {'code': -32602, 'message': 'wrong id'},
            },
        ]
        valid = (
            {
                'jsonrpc': '2.0',
                'id': identity,
                'result': {'content': [{'type': 'text', 'text': 'ok'}]},
            }
            if case % 3 == 0
            else {
                'jsonrpc': '2.0',
                'id': None if case % 3 == 1 else identity,
                'error': {'code': -32602, 'message': 'one reply'},
            }
        )
        if encoding == 'json':
            chosen = valid if case % 2 == 0 else rng.choice(noise)
            expected.append(
                'ok'
                if 'result' in chosen and chosen['id'] == identity
                else 'error'
                if chosen is valid
                else 'reject',
            )
            return Response(
                200,
                headers={'Content-Type': 'application/json'},
                json=chosen,
            )
        prefix = [rng.choice(noise) for _ in range(rng.randrange(40))]
        suffix = [rng.choice([*noise, valid]) for _ in range(rng.randrange(40))]
        expected.append('ok' if 'result' in valid else 'error')
        messages = [*prefix, valid, *suffix]
        content = ''.join(
            'data: ' + json.dumps(item) + '\n\n' for item in messages
        ).encode()
        return Response(
            200,
            headers={'Content-Type': 'text/event-stream'},
            content=content,
        )

    manager = wire_manager(monkeypatch, handler)
    try:
        await manager.replace_scope('scout', 'a', document())
        client = manager.for_scope('scout', 'a')
        await client.list_tools('memory')
        start = len(methods)
        try:
            output = await client.call_tool('memory', 'echo', {})
            assert output == 'ok'
            actual = 'ok'
        except MCPToolError:
            actual = 'error'
        except MCPConnectionError:
            actual = 'reject'
        assert actual == expected[0]
        assert methods[start:] == ['tools/list', 'tools/call']
    finally:
        await manager.dispose()


async def test_cancelled_call_read_timeout_reconnects_without_cooldown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started, timeout = asyncio.Event(), asyncio.Event()
    initializations = []
    calls = []

    async def handler(request: Request) -> Response:
        message = json.loads(request.content) if request.content else {}
        if message.get('method') == 'initialize':
            initializations.append(message['id'])
            return response(
                request,
                {
                    'protocolVersion': '2025-03-26',
                    'capabilities': {'tools': {}},
                    'serverInfo': {'name': 'test', 'version': '1'},
                },
            )
        if initial := normal(request):
            return initial
        if message.get('method') == 'tools/list':
            return response(
                request,
                {'tools': [{'name': 'echo', 'inputSchema': {'type': 'object'}}]},
            )
        calls.append(message['id'])
        if len(calls) == 1:
            started.set()
            await timeout.wait()
            raise ReadTimeout('abandoned request received no response', request=request)
        return response(request, {'content': [{'type': 'text', 'text': 'ok'}]})

    manager = wire_manager(monkeypatch, handler)
    try:
        await manager.replace_scope('scout', 'a', document())
        client = manager.for_scope('scout', 'a')
        abandoned = asyncio.create_task(client.call_tool('memory', 'echo', {}))
        await asyncio.wait_for(started.wait(), 1)
        abandoned.cancel()
        with pytest.raises(asyncio.CancelledError):
            await abandoned
        old = manager.dynamic.entries[0]
        assert not old.users
        timeout.set()
        assert old.connection.task is not None
        await asyncio.wait_for(old.connection.task, 1)
        assert old.connection.session is None
        assert await client.call_tool('memory', 'echo', {}) == 'ok'
        assert await client.call_tool('memory', 'echo', {}) == 'ok'
        assert len(initializations) == 2
        assert not manager.dynamic.cooldowns
    finally:
        timeout.set()
        await manager.dispose()
