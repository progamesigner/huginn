import asyncio
from collections.abc import Callable
from typing import Any

from mcp.server.context import ServerRequestContext
from mcp.server.lowlevel import Server
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import (
    CallToolRequestParams,
    CallToolResult,
    ListToolsResult,
    PaginatedRequestParams,
    TextContent,
    Tool,
)
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from app.contracts.jobs import JobOrigin, WorkerToolsContract
from app.core.exceptions import AppError
from lib.mcp import MCPError

from .contracts import JobServiceContract
from .entities import Job

PATH = '/v1/worker/mcp'
NOTIFY = Tool(
    name='notify_user',
    description='Send a message to the person this job is for, in the chat it came from.',
    input_schema={
        'type': 'object',
        'properties': {'text': {'type': 'string', 'minLength': 1, 'maxLength': 8000}},
        'required': ['text'],
    },
)


def _token(headers: dict[bytes, bytes] | None, value: str | None = None) -> str:
    raw = (
        value
        if value is not None
        else (headers or {}).get(b'authorization', b'').decode()
    )
    scheme, _, credential = raw.partition(' ')
    return credential.strip() if scheme.lower() == 'bearer' else ''


def _text(text: str, *, error: bool = False) -> CallToolResult:
    return CallToolResult(content=[TextContent(type='text', text=text)], is_error=error)


class WorkerMCP:
    """The MCP server a running job calls back into, scoped by its job token."""

    service: Callable[[], JobServiceContract]
    tools: Callable[[], WorkerToolsContract | None]
    server: Server[Any]
    inner: ASGIApp
    task: asyncio.Task[None] | None
    stop: asyncio.Event

    # NOTE: resolved per request, so starting the server needs no database
    def __init__(
        self,
        service: Callable[[], JobServiceContract],
        tools: Callable[[], WorkerToolsContract | None] = lambda: None,
    ) -> None:
        self.service = service
        self.tools = tools
        self.task = None
        self.stop = asyncio.Event()
        # NOTE: the low-level server, because each job token sees its own tool list
        self.server = Server(
            'huginn-worker',
            instructions='Tools for a job Huginn handed to this agent.',
            on_list_tools=self._list_tools,
            on_call_tool=self._call_tool,
        )
        # NOTE: bearer job tokens authenticate callers; the Host check would only
        # refuse the proxy's public hostname
        self.inner = self.server.streamable_http_app(
            streamable_http_path=PATH,
            stateless_http=True,
            json_response=True,
            transport_security=TransportSecuritySettings(
                enable_dns_rebinding_protection=False,
            ),
        )

    async def start(self) -> None:
        ready = asyncio.Event()
        self.stop = asyncio.Event()
        self.task = asyncio.create_task(self._serve(ready))
        await ready.wait()

    async def dispose(self) -> None:
        if self.task is not None:
            self.stop.set()
            await self.task
            self.task = None

    # NOTE: anyio requires the session manager to enter and exit in one task
    async def _serve(self, ready: asyncio.Event) -> None:
        async with self.server.session_manager.run():
            ready.set()
            await self.stop.wait()

    async def _job(self, ctx: ServerRequestContext[Any]) -> tuple[str, Job | None]:
        request = ctx.request
        headers = getattr(request, 'headers', None)
        token = _token(None, headers.get('authorization') if headers else None)
        return token, await self.service().running(token)

    def _lent(self, job: Job | None) -> tuple[WorkerToolsContract, JobOrigin] | None:
        tools = self.tools()
        if job is None or job.origin_scope is None or tools is None:
            return None
        return tools, job.origin_scope

    async def _list_tools(
        self,
        ctx: ServerRequestContext[Any],
        _params: PaginatedRequestParams | None,
    ) -> ListToolsResult:
        _, job = await self._job(ctx)
        listed = [NOTIFY]
        if lent := self._lent(job):
            tools, origin = lent
            listed.extend(
                Tool(
                    name=tool.name,
                    description=tool.description,
                    input_schema=tool.input_schema,
                )
                for tool in await tools.list(origin)
                if tool.name != NOTIFY.name
            )
        return ListToolsResult(tools=listed)

    async def _call_tool(
        self,
        ctx: ServerRequestContext[Any],
        params: CallToolRequestParams,
    ) -> CallToolResult:
        token, job = await self._job(ctx)
        arguments = dict(params.arguments or {})
        try:
            if params.name == NOTIFY.name:
                text = arguments.get('text')
                if not isinstance(text, str) or not 0 < len(text) <= 8000:
                    return _text('text must be 1 to 8000 characters', error=True)
                await self.service().notify(token, text)
                return _text('sent')
            if lent := self._lent(job):
                tools, origin = lent
                return _text(await tools.call(origin, params.name, arguments))
        except (AppError, LookupError, MCPError, ValueError) as error:
            return _text(str(error) or type(error).__name__, error=True)
        return _text(f'unknown tool {params.name!r}', error=True)

    # NOTE: an object, not a function, so routing hands it the raw ASGI call
    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope['type'] == 'http':
            token = _token(dict(scope.get('headers') or []))
            if not token or await self.service().running(token) is None:
                response = JSONResponse(
                    {'error': 'a running job token is required'},
                    status_code=401,
                    headers={'WWW-Authenticate': 'Bearer'},
                )
                await response(scope, receive, send)
                return
        await self.inner(scope, receive, send)
