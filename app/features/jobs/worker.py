import asyncio
from collections.abc import Callable
from typing import Annotated

from mcp.server import mcpserver
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import Field
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from .contracts import JobServiceContract

PATH = '/v1/worker/mcp'


def _token(headers: dict[bytes, bytes] | None, value: str | None = None) -> str:
    raw = (
        value
        if value is not None
        else (headers or {}).get(b'authorization', b'').decode()
    )
    scheme, _, credential = raw.partition(' ')
    return credential.strip() if scheme.lower() == 'bearer' else ''


class WorkerMCP:
    """The MCP server a running job calls back into, scoped by its job token."""

    service: Callable[[], JobServiceContract]
    server: mcpserver.MCPServer
    inner: ASGIApp
    task: asyncio.Task[None] | None
    stop: asyncio.Event

    # NOTE: resolved per request, so starting the server needs no database
    def __init__(self, service: Callable[[], JobServiceContract]) -> None:
        self.service = service
        self.task = None
        self.stop = asyncio.Event()
        self.server = mcpserver.MCPServer(
            'huginn-worker',
            instructions='Tools for a job Huginn handed to this agent.',
        )
        self.server.add_tool(self._notify_user, name='notify_user')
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

    async def _notify_user(
        self,
        text: Annotated[str, Field(min_length=1, max_length=8000)],
        ctx: mcpserver.Context,
    ) -> str:
        """Send a message to the person this job is for, in the chat it came from."""
        request = ctx.request_context.request
        token = _token(None, request.headers.get('authorization') if request else None)
        await self.service().notify(token, text)
        return 'sent'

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
