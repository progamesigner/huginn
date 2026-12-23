import asyncio
import json
import re
from collections.abc import (
    AsyncGenerator,
    Callable,
    Generator,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import (
    AbstractAsyncContextManager,
    AsyncExitStack,
    asynccontextmanager,
    contextmanager,
    suppress,
)
from dataclasses import dataclass
from typing import cast, override

from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import ConnectionClosedError, SessionNotFoundError
from mcp.shared.exceptions import MCPError as TransportError
from mcp.types import CONNECTION_CLOSED, CallToolResult, TextContent
from pydantic import JsonValue
from structlog.stdlib import BoundLogger

from .contracts import HTTPConnector, MCPClientContract, MCPSession, URLChecker
from .dynamic import DynamicMCPPolicy, MergeResult, validate_policy
from .exceptions import (
    DynamicMCPFailure,
    MCPConnectionError,
    MCPConnectionRetired,
    MCPToolError,
    UnknownMCPServerError,
)
from .runtime import DynamicRuntime, ScopedMCPClient
from .types import MCPServer, MCPToolInfo

type Connector = Callable[[MCPServer], AbstractAsyncContextManager[MCPSession]]

_RECONNECT_COOLDOWN = 30.0
_HEARTBEAT_INTERVAL = 30.0


# NOTE: a bindable holder, since a bare callable type cannot key a container binding
@dataclass(frozen=True)
class MCPTransport:
    connector: Connector


def streamable_http_connector(http: HTTPConnector) -> Connector:
    @asynccontextmanager
    async def connect(server: MCPServer) -> AsyncGenerator[ClientSession]:
        async with (
            http.connect(headers=server.headers) as client,
            streamable_http_client(server.url, http_client=client) as (read, write),
            ClientSession(read, write) as session,
        ):
            await session.initialize()
            yield session

    return connect


def _describe(error: BaseException | None) -> str:
    # NOTE: anyio task groups bury the real failure inside ExceptionGroup
    if error is None:
        return 'connection closed unexpectedly'
    if isinstance(error, BaseExceptionGroup):
        return '; '.join(_describe(exception) for exception in error.exceptions)
    return f'{type(error).__name__}: {error}'


def _leaves(value: JsonValue) -> Iterator[str]:
    if isinstance(value, dict):
        for item in value.values():
            yield from _leaves(item)
    elif isinstance(value, list):
        for item in value:
            yield from _leaves(item)
    elif isinstance(value, str):
        yield value
    elif value is not None:
        yield json.dumps(value)


def _render(
    result: CallToolResult,
    *,
    structured: bool = False,
    complete: bool = False,
) -> str:
    if result.is_error:
        payload = result.structured_content
        code = payload.get('code') if isinstance(payload, dict) else None
        raise MCPToolError(code if isinstance(code, str) else None)
    if structured and result.structured_content is not None:
        return json.dumps(result.structured_content)
    text = '\n'.join(
        block.text for block in result.content if isinstance(block, TextContent)
    )
    if not text and result.structured_content is not None:
        return json.dumps(result.structured_content)
    # NOTE: append only what the text omits, so mirrored or wrapped payloads stay quiet
    if (
        complete
        and result.structured_content is not None
        and not all(leaf in text for leaf in _leaves(result.structured_content))
    ):
        payload = json.dumps(result.structured_content, ensure_ascii=False)
        return f'{text}\n\n{payload}'
    return text


class _Connection:
    server: MCPServer
    connector: Connector
    cooldown: float
    session: MCPSession | None
    task: asyncio.Task[None] | None
    ready: asyncio.Event
    stop: asyncio.Event
    error: BaseException | None
    lock: asyncio.Lock
    retry_at: float
    announced: bool
    logger: BoundLogger

    def __init__(
        self,
        server: MCPServer,
        connector: Connector,
        logger: BoundLogger,
        cooldown: float = _RECONNECT_COOLDOWN,
        timeout: float | None = None,
        dynamic: bool = False,
    ) -> None:
        self.started = False
        self.dynamic = dynamic
        self.timeout = timeout
        self.logger = logger
        self.server = server
        self.connector = connector
        self.cooldown = cooldown
        self.session = None
        self.task = None
        self.ready = asyncio.Event()
        self.stop = asyncio.Event()
        self.error = None
        self.lock = asyncio.Lock()
        self.retry_at = 0.0
        self.announced = False

    @property
    def connected(self) -> bool:
        if self.dynamic:
            return (
                self.session is not None
                and self.ready.is_set()
                and not self.stop.is_set()
            )
        return self.session is not None

    def request_stop(self) -> None:
        self.stop.set()
        if self.dynamic:
            self.ready.set()
            if self.session is None and self.task is not None:
                self.task.cancel()

    async def aclose(self) -> None:
        self.request_stop()
        if self.task is not None:
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None

    @contextmanager
    def _boundary(self) -> Generator[None]:
        try:
            yield
        except MCPConnectionRetired:
            raise
        except MCPToolError as error:
            if not self.dynamic:
                raise
            code = error.code
            if code is not None and not re.fullmatch(r'[A-Za-z0-9_.:-]{1,64}', code):
                code = None
            raise MCPToolError(code) from None
        except TransportError as error:
            if not self.dynamic:
                raise
            if isinstance(error, (ConnectionClosedError, SessionNotFoundError)):
                raise DynamicMCPFailure() from None
            code = str(error.code) if -(10**32) < error.code < 10**32 else None
            raise MCPToolError(code) from None
        except Exception:
            if not self.dynamic:
                raise
            raise DynamicMCPFailure() from None

    async def ensure(self) -> None:
        with self._boundary():
            await self._ensure()

    async def _ensure(self) -> None:
        if self.dynamic:
            await self._ensure_dynamic()
            return
        if self.connected:
            return

        async with self.lock:
            if self.session is not None:
                return

            loop = asyncio.get_running_loop()
            if loop.time() < self.retry_at:
                raise MCPConnectionError(f'{self.server.name}: not connected')

            await self.aclose()
            try:
                await self._launch()
            except MCPConnectionError as error:
                self.retry_at = loop.time() + self.cooldown
                self._announce(error)
                raise

            self._recovered()

    async def _ensure_dynamic(self) -> None:
        async with self.lock:
            if self.connected:
                return
            if self.stop.is_set():
                raise MCPConnectionRetired()
            if not self.started:
                await self._launch()
            else:
                await self.ready.wait()
            if self.stop.is_set():
                raise MCPConnectionRetired()
            self._require()

    async def call_tool(
        self,
        tool: str,
        arguments: Mapping[str, JsonValue],
        *,
        structured: bool = False,
        complete: bool = False,
    ) -> str:
        with self._boundary():
            result = await self.request(tool, arguments)
            return _render(result, structured=structured, complete=complete)

    async def request(
        self,
        tool: str,
        arguments: Mapping[str, JsonValue],
    ) -> CallToolResult:
        try:
            result = await self._require().call_tool(tool, dict(arguments))
        except TransportError as error:
            if self.dynamic:
                raise
            # NOTE: never replayed, since the server may already have run the tool
            await self._discard(error)
            raise MCPConnectionError(
                f'{self.server.name}: connection closed',
            ) from error
        return result

    async def list_tools(self) -> tuple[MCPToolInfo, ...]:
        with self._boundary():
            return await self._list_tools()

    async def _list_tools(self) -> tuple[MCPToolInfo, ...]:
        try:
            result = await self._require().list_tools()
        except TransportError as error:
            if self.dynamic:
                raise
            await self._discard(error)
            await self.ensure()
            result = await self._require().list_tools()
        return tuple(
            MCPToolInfo(
                name=tool.name,
                description=tool.description or '',
                input_schema=tool.input_schema,
            )
            for tool in result.tools
        )

    async def _discard(self, error: TransportError) -> None:
        if error.code != CONNECTION_CLOSED:
            raise error
        async with self.lock:
            await self.aclose()

    def _announce(self, error: MCPConnectionError) -> None:
        if self.announced:
            return

        self.announced = True
        self.logger.warning(
            'MCP server %s is unavailable; its tools will be absent (%s)',
            self.server.name,
            error,
        )

    def _recovered(self) -> None:
        if not self.announced:
            return

        self.announced = False
        self.logger.info('MCP server %s answered again', self.server.name)

    async def _launch(self) -> None:
        self.started = True
        self.error = None
        self.ready = asyncio.Event()
        self.stop = asyncio.Event()
        self.task = asyncio.create_task(self._serve())
        try:
            async with asyncio.timeout(self.timeout):
                await self.ready.wait()
        except TimeoutError:
            if self.dynamic:
                if self.stop.is_set():
                    raise MCPConnectionRetired() from None
                self.request_stop()
                raise MCPConnectionError('dynamic MCP connection timed out') from None
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None
            raise MCPConnectionError('dynamic MCP connection timed out') from None
        if self.dynamic and self.stop.is_set():
            raise MCPConnectionRetired()
        if self.session is None:
            raise MCPConnectionError(
                f'{self.server.name}: {_describe(self.error)}',
            ) from self.error

    def _require(self) -> MCPSession:
        if not self.connected or self.session is None:
            raise MCPConnectionError(f'{self.server.name}: not connected')
        return self.session

    async def _serve(self) -> None:
        try:
            async with AsyncExitStack() as stack:
                async with asyncio.timeout(self.timeout if self.dynamic else None):
                    session = await stack.enter_async_context(
                        self.connector(self.server),
                    )
                if self.dynamic and self.stop.is_set():
                    return
                self.session = session
                self.ready.set()
                await self.stop.wait()
        except Exception as error:
            # The failure is reported to callers through `self.error`.
            if self.dynamic:
                self.error = DynamicMCPFailure()
                self.logger.debug('Dynamic MCP connection ended')
            else:
                self.logger.debug(
                    'MCP connection to %s ended',
                    self.server.name,
                    exc_info=True,
                )
                self.error = error
        finally:
            if self.dynamic and self.session is not None:
                self.stop.set()
            self.session = None
            self.ready.set()


class MCPManager(MCPClientContract):
    connections: dict[str, _Connection]
    connector: Connector
    servers: tuple[MCPServer, ...]
    interval: float
    heartbeat: asyncio.Task[None] | None

    def __init__(
        self,
        servers: Sequence[MCPServer],
        connector: Connector,
        logger: BoundLogger,
        cooldown: float = _RECONNECT_COOLDOWN,
        interval: float = _HEARTBEAT_INTERVAL,
        *,
        dynamic_policy: DynamicMCPPolicy | None = None,
        dynamic_connector: Connector | None = None,
        dynamic_url_check: URLChecker | None = None,
    ) -> None:
        if dynamic_policy is not None and dynamic_url_check is None:
            raise ValueError('dynamic MCP URL checker is required')
        if dynamic_policy is not None and dynamic_url_check is not None:
            validate_policy(dynamic_policy, dynamic_url_check)
        policy = (dynamic_policy or DynamicMCPPolicy()).model_copy(deep=True)
        self.dynamic = DynamicRuntime(
            self,
            policy,
            dynamic_connector,
            logger,
            dynamic_url_check,
        )
        self.connector = connector
        self.servers = tuple(servers)
        self.interval = interval
        self.heartbeat = None
        self.connections = {
            server.name: _Connection(server, connector, logger, cooldown)
            for server in self.servers
        }

    async def replace_scope(
        self,
        agent: str,
        scope: str,
        document: Mapping[str, object],
    ) -> MergeResult:
        return await self.dynamic.replace(agent, scope, document)

    def for_scope(self, agent: str, scope: str) -> ScopedMCPClient:
        return ScopedMCPClient(self.dynamic, agent, scope)

    async def dispose(self) -> None:
        await self.dynamic.dispose()
        await self._stop_beating()
        await asyncio.gather(
            *(connection.aclose() for connection in self.connections.values()),
        )
        self.connections.clear()

    async def start(self) -> None:
        await self.refresh()
        if self.connections:
            self.heartbeat = asyncio.create_task(self._beat())

    async def refresh(self) -> None:
        await asyncio.gather(
            *(self._reach(connection) for connection in self.connections.values()),
        )

    @override
    async def call_tool(
        self,
        server: str,
        tool: str,
        arguments: Mapping[str, JsonValue],
    ) -> str:
        connection = self._connection(server)
        await connection.ensure()
        return await connection.call_tool(tool, arguments)

    @override
    async def call_tool_result(
        self,
        server: str,
        tool: str,
        arguments: Mapping[str, JsonValue],
    ) -> str:
        connection = self._connection(server)
        await connection.ensure()
        return await connection.call_tool(tool, arguments, structured=True)

    @override
    async def call_tool_parts(
        self,
        server: str,
        tool: str,
        arguments: Mapping[str, JsonValue],
    ) -> tuple[Mapping[str, JsonValue] | None, str]:
        connection = self._connection(server)
        await connection.ensure()
        result = await connection.request(tool, arguments)
        text = _render(result)
        return cast(Mapping[str, JsonValue] | None, result.structured_content), text

    @override
    async def call_tool_for_model(
        self,
        server: str,
        tool: str,
        arguments: Mapping[str, JsonValue],
    ) -> str:
        connection = self._connection(server)
        await connection.ensure()
        return await connection.call_tool(tool, arguments, complete=True)

    @override
    async def list_tools(self, server: str) -> tuple[MCPToolInfo, ...]:
        connection = self._connection(server)
        await connection.ensure()
        return await connection.list_tools()

    @override
    def unavailable(self) -> tuple[str, ...]:
        return tuple(
            name
            for name, connection in self.connections.items()
            if not connection.connected
        )

    async def _beat(self) -> None:
        while True:
            await asyncio.sleep(self.interval)
            await self.refresh()

    async def _reach(self, connection: _Connection) -> None:
        with suppress(MCPConnectionError):
            await connection.ensure()

    async def _stop_beating(self) -> None:
        if self.heartbeat is None:
            return

        self.heartbeat.cancel()
        await asyncio.gather(self.heartbeat, return_exceptions=True)
        self.heartbeat = None

    def _connection(self, server: str) -> _Connection:
        if server not in self.connections:
            raise UnknownMCPServerError(f'mcp server {server!r} is not configured')
        return self.connections[server]
