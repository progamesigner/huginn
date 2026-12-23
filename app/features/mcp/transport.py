import json
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from typing import override

from httpx2 import (
    URL,
    AsyncBaseTransport,
    AsyncByteStream,
    AsyncClient,
    EventSource,
    Request,
    Response,
)
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.types import (
    CallToolResult,
    JSONRPCError,
    JSONRPCResponse,
    ListToolsResult,
    jsonrpc_message_adapter,
)
from pydantic import JsonValue

from lib.egress import PinnedHTTPTransport
from lib.mcp import Connector, MCPServer
from lib.mcp.contracts import MCPSession
from lib.mcp.dynamic import DynamicMCPPolicy
from lib.observability import opaque_logs


def dynamic_connector(policy: DynamicMCPPolicy) -> Connector:
    policy = policy.model_copy(deep=True)

    @asynccontextmanager
    async def connect(server: MCPServer) -> AsyncGenerator[MCPSession]:
        rules = policy.hosts[URL(server.url).host]

        def response_limit(request: Request) -> int:
            if request.method == 'POST':
                try:
                    if json.loads(request.content).get('method') == 'tools/list':
                        return rules.max_tools_response_bytes
                except ValueError, AttributeError:
                    pass
            return rules.max_result_bytes

        with opaque_logs(('mcp', 'httpcore2')):
            async with (
                AsyncClient(
                    headers=dict(server.headers),
                    transport=_DynamicHTTPTransport(
                        PinnedHTTPTransport(
                            server.url,
                            allow_private=rules.allow_private,
                            allow_http=rules.allow_http,
                            path_prefix=server.path_prefix,
                            max_response_bytes=response_limit,
                        ),
                    ),
                    trust_env=False,
                    follow_redirects=False,
                    timeout=policy.call_timeout,
                ) as client,
                streamable_http_client(server.url, http_client=client) as (read, write),
                ClientSession(read, write) as session,
            ):
                await session.initialize()
                yield _DynamicSession(session)

    return connect


class _DynamicSession:
    def __init__(self, session: ClientSession) -> None:
        self.session = session

    async def list_tools(self) -> ListToolsResult:
        with opaque_logs(('mcp', 'httpcore2')):
            return await self.session.list_tools()

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, JsonValue],
    ) -> CallToolResult:
        with opaque_logs(('mcp', 'httpcore2')):
            return await self.session.call_tool(name, arguments)


class _DynamicHTTPTransport(AsyncBaseTransport):
    def __init__(self, transport: AsyncBaseTransport) -> None:
        self.transport = transport

    @override
    async def handle_async_request(self, request: Request) -> Response:
        if request.method == 'GET':
            return Response(405, request=request)
        response = await self.transport.handle_async_request(request)
        response.request = request
        if (
            request.method == 'POST'
            and 'id' in json.loads(request.content)
            and response.status_code != 202
        ):
            kind = (
                response.headers.get('content-type', '')
                .partition(';')[0]
                .strip()
                .lower()
            )
            # NOTE: SDK-local parse errors must stay distinct from valid peer RPC errors.
            try:
                request_id = json.loads(request.content)['id']
                if kind == 'application/json':
                    reply = _matching_reply(await response.aread(), request_id)
                    if reply is None:
                        raise ValueError(
                            'dynamic MCP reply does not match this request',
                        )
                    headers = response.headers.copy()
                    headers.pop('content-length', None)
                    headers.pop('transfer-encoding', None)
                    response = Response(
                        response.status_code,
                        headers=headers,
                        content=reply.model_dump_json(by_alias=True),
                        request=request,
                    )
                elif kind == 'text/event-stream':
                    response = Response(
                        response.status_code,
                        headers=response.headers,
                        stream=_ValidatedEvents(response, request, request_id),
                        request=request,
                    )
                else:
                    raise ValueError('dynamic MCP reply has an invalid content type')
            except Exception:
                await response.aclose()
                raise
        return response

    @override
    async def aclose(self) -> None:
        await self.transport.aclose()


def _matching_reply(
    data: bytes | str,
    request_id: object,
) -> JSONRPCResponse | JSONRPCError | None:
    value = json.loads(data)
    message = jsonrpc_message_adapter.validate_python(value, by_name=False)
    if not isinstance(message, (JSONRPCResponse, JSONRPCError)) or 'method' in value:
        return None
    if ('result' in value) == ('error' in value):
        return None
    identity = value['id']
    if isinstance(message, JSONRPCError) and identity is None:
        return message
    if type(identity) is type(request_id) and identity == request_id:
        return message
    return None


class _ValidatedEvents(AsyncByteStream):
    def __init__(
        self,
        response: Response,
        request: Request,
        request_id: object,
    ) -> None:
        self.response = Response(
            response.status_code,
            headers=response.headers,
            stream=response.stream,
            request=request,
        )
        self.request_id = request_id

    @override
    async def __aiter__(self) -> AsyncIterator[bytes]:
        try:
            async for event in EventSource(self.response):
                if event.event != 'message' or not event.data:
                    continue
                reply = _matching_reply(event.data, self.request_id)
                if reply is not None:
                    yield (
                        'data: ' + reply.model_dump_json(by_alias=True) + '\n\n'
                    ).encode()
                    return
            raise ValueError('dynamic MCP stream ended without a matching reply')
        finally:
            await self.aclose()

    @override
    async def aclose(self) -> None:
        await self.response.aclose()
