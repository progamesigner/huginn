import asyncio
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID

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
from starlette.requests import Request
from starlette.types import ASGIApp, Receive, Scope, Send

from app.contracts.runs import (
    NOTIFY_TOOL,
    SCHEDULES_TOOL,
    RunClaim,
    RunOrigin,
    WorkerToolsContract,
)
from app.core.codespaces import Code
from app.core.exceptions import AppError
from app.core.executors import executor_selection
from app.core.recurrence import resolve_rrule
from app.core.renderers import problem_response
from app.features.interactions.entities import MARK
from lib.mcp import MCPError

from .contracts import RunServiceContract, ScheduleServiceContract
from .entities import Run, RunScope, ScheduleSpec

PATH = '/v1/worker/mcp'
NOTIFY = Tool(
    name=NOTIFY_TOOL,
    description='Send a message to the person this run is for, in the chat it came from.',
    input_schema={
        'type': 'object',
        'properties': {'text': {'type': 'string', 'minLength': 1, 'maxLength': 8000}},
        'required': ['text'],
    },
)
SCHEDULES = Tool(
    name=SCHEDULES_TOOL,
    description=(
        'Manage recurring schedules in the conversation this run came from. '
        'Accepts RFC 5545 rrule or a five-field cron shorthand converted to rrule.'
    ),
    input_schema={
        'type': 'object',
        'properties': {
            'action': {
                'type': 'string',
                'enum': ['create', 'list', 'update', 'delete'],
            },
            'id': {'type': 'string'},
            'rrule': {'type': 'string'},
            'cron': {'type': 'string'},
            'timezone': {'type': 'string'},
            'prompt': {'type': 'string'},
            'executor': {'type': 'string'},
        },
        'required': ['action'],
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
    service: Callable[[], RunServiceContract]
    tools: Callable[[], WorkerToolsContract | None]
    schedules: Callable[[], ScheduleServiceContract | None]
    server: Server[Any]
    inner: ASGIApp
    task: asyncio.Task[None] | None
    stop: asyncio.Event

    # NOTE: resolved per request, so starting the server needs no database
    def __init__(
        self,
        service: Callable[[], RunServiceContract],
        tools: Callable[[], WorkerToolsContract | None] = lambda: None,
        schedules: Callable[[], ScheduleServiceContract | None] = lambda: None,
    ) -> None:
        self.service = service
        self.tools = tools
        self.schedules = schedules
        self.task = None
        self.stop = asyncio.Event()
        # NOTE: the low-level server, because each run token sees its own tool list
        self.server = Server(
            'huginn-worker',
            instructions='Tools for a run Huginn handed to this agent.',
            on_list_tools=self._list_tools,
            on_call_tool=self._call_tool,
        )
        # NOTE: bearer run tokens authenticate callers; the Host check would only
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

    async def _claimed_run(
        self,
        ctx: ServerRequestContext[Any],
    ) -> tuple[str, Run | None]:
        request = ctx.request
        headers = getattr(request, 'headers', None)
        token = _token(None, headers.get('authorization') if headers else None)
        return token, await self.service().running(token)

    def _lent(self, run: Run | None) -> tuple[WorkerToolsContract, RunOrigin] | None:
        tools = self.tools()
        origin = self._origin(run)
        return None if origin is None or tools is None else (tools, origin)

    @staticmethod
    def _origin(run: Run | None) -> RunOrigin | None:
        """Who the run acts for, now that the token of its claim was checked."""
        if run is None or run.origin_scope is None:
            return None
        return run.origin_scope.model_copy(
            update={
                'run_id': run.id,
                'run_claim': RunClaim(run=run.id, number=run.claim),
                'worker_attempt': run.attempt if run.kind != 'turn' else None,
            },
        )

    def _gated(self, run: Run | None) -> tuple[WorkerToolsContract, RunOrigin] | None:
        """Where a harness tool's call is checked, even for a run that names no one."""
        if (lent := self._lent(run)) is not None:
            return lent
        tools = self.tools()
        if run is None or tools is None:
            return None
        return tools, RunOrigin(
            agent=run.agent or '',
            actor='run',
            channel=run.origin_channel or '',
            chat=run.origin_chat or '',
        )

    async def _offered(self, run: Run | None, name: str) -> bool:
        if (gated := self._gated(run)) is None:
            return True
        tools, origin = gated
        return await tools.offered(origin, name)

    async def _fallback_schedules(self, run: Run) -> bool:
        # NOTE: an agent's own denied schedules tool must not bring back this one
        if (lent := self._lent(run)) is not None:
            tools, origin = lent
            if await tools.has(origin, SCHEDULES.name):
                return False
        return await self._offered(run, SCHEDULES.name)

    async def _admit(
        self,
        run: Run | None,
        name: str,
        arguments: dict[str, Any],
    ) -> None:
        if (gated := self._gated(run)) is not None:
            tools, origin = gated
            await tools.admit(origin, name, arguments)

    async def _finished(
        self,
        run: Run | None,
        name: str,
        arguments: dict[str, Any],
        result: CallToolResult,
    ) -> None:
        if (gated := self._gated(run)) is not None:
            tools, origin = gated
            text = ''.join(c.text for c in result.content if isinstance(c, TextContent))
            await tools.finished(origin, name, arguments, text, bool(result.is_error))

    async def _reported(
        self,
        run: Run | None,
        name: str,
        arguments: dict[str, Any],
        work: Awaitable[CallToolResult],
    ) -> CallToolResult:
        """Run an admitted harness tool; after_tool hears of it however it ends."""
        result = _text('the call did not finish', error=True)
        try:
            result = await work
        finally:
            await self._finished(run, name, arguments, result)
        return result

    async def _list_tools(
        self,
        ctx: ServerRequestContext[Any],
        _params: PaginatedRequestParams | None,
    ) -> ListToolsResult:
        _, run = await self._claimed_run(ctx)
        if run and run.origin_scope and run.origin_scope.discussion:
            return ListToolsResult(tools=[])
        listed = list[Tool]()
        if await self._offered(run, NOTIFY.name):
            listed.append(NOTIFY)
        borrowed = list[Tool]()
        if lent := self._lent(run):
            tools, origin = lent
            borrowed.extend(
                Tool(
                    name=tool.name,
                    description=tool.description,
                    input_schema=tool.input_schema,
                )
                for tool in await tools.list(origin)
                if tool.name != NOTIFY.name
            )
        # NOTE: an agent without its own schedules tool still manages this chat's
        if (
            run is not None
            and run.origin_scope is not None
            and self.schedules() is not None
            and SCHEDULES.name not in run.origin_scope.denied_tools
            and all(tool.name != SCHEDULES.name for tool in borrowed)
            and await self._fallback_schedules(run)
        ):
            listed.append(SCHEDULES)
        return ListToolsResult(tools=[*listed, *borrowed])

    async def _call_schedules(
        self,
        run: Run,
        arguments: dict[str, Any],
    ) -> CallToolResult:
        scheduler = self.schedules()
        origin = self._origin(run)
        if scheduler is None or origin is None or SCHEDULES.name in origin.denied_tools:
            return _text('schedules tool is unavailable for this run', error=True)
        action = arguments.get('action')
        scope = RunScope(
            creator=f'agent:{origin.agent}',
            channel=origin.channel,
            chat=origin.chat,
            executors=frozenset(
                executor_selection(value).executor for value in run.executors
            ),
        )
        if action == 'list':
            rows = await scheduler.for_conversation(scope)
            return _text(
                '\n'.join(row.model_dump_json() for row in rows)
                or 'No schedules in this conversation.',
            )
        if action == 'delete':
            raw_id = arguments.get('id')
            if not isinstance(raw_id, str):
                return _text('delete needs a schedule id', error=True)
            await scheduler.delete(scope, UUID(raw_id))
            return _text(f'Deleted schedule {raw_id}.')
        if action in ('create', 'update'):
            rrule = arguments.get('rrule')
            cron = arguments.get('cron')
            timezone = arguments.get('timezone')
            prompt = arguments.get('prompt')
            if not (isinstance(timezone, str) and isinstance(prompt, str)):
                return _text(
                    f'{action} needs rrule (or cron), timezone and prompt',
                    error=True,
                )
            resolved = resolve_rrule(
                rrule=rrule if isinstance(rrule, str) else None,
                cron=cron if isinstance(cron, str) else None,
            )
            raw_id = arguments.get('id')
            schedule_id = UUID(raw_id) if isinstance(raw_id, str) else None
            if action == 'update' and schedule_id is None:
                return _text('update needs a schedule id', error=True)
            executor = arguments.get('executor')
            saved = await scheduler.save(
                scope,
                ScheduleSpec(
                    rrule=resolved,
                    timezone=timezone,
                    kind='prompt' if isinstance(executor, str) else 'turn',
                    prompt=prompt,
                    executor=executor if isinstance(executor, str) else None,
                    origin_scope=origin,
                    timeout_s=run.timeout_s,
                    max_attempts=run.max_attempts,
                ),
                id=schedule_id,
            )
            return _text(saved.model_dump_json())
        return _text(f'unknown schedules action {action!r}', error=True)

    async def _call_tool(
        self,
        ctx: ServerRequestContext[Any],
        params: CallToolRequestParams,
    ) -> CallToolResult:
        token, run = await self._claimed_run(ctx)
        if run and run.origin_scope and run.origin_scope.discussion:
            return _text('Discussion runners cannot borrow tools', error=True)
        arguments = dict(params.arguments or {})
        try:
            if params.name == NOTIFY.name:
                text = arguments.get('text')
                if isinstance(text, str):
                    # NOTE: model text never carries the mark of an approval card
                    text = arguments['text'] = text.replace(MARK, '')
                if not isinstance(text, str) or not 0 < len(text) <= 8000:
                    return _text('text must be 1 to 8000 characters', error=True)
                await self._admit(run, NOTIFY.name, arguments)

                async def send() -> CallToolResult:
                    await self.service().notify(token, text)
                    return _text('sent')

                return await self._reported(run, NOTIFY.name, arguments, send())
            if lent := self._lent(run):
                tools, origin = lent
                if await tools.has(origin, params.name):
                    return _text(await tools.call(origin, params.name, arguments))
            if params.name == SCHEDULES.name and run is not None:
                await self._admit(run, SCHEDULES.name, arguments)
                return await self._reported(
                    run,
                    SCHEDULES.name,
                    arguments,
                    self._call_schedules(run, arguments),
                )
        except (AppError, LookupError, MCPError, ValueError) as error:
            return _text(str(error) or type(error).__name__, error=True)
        return _text(f'unknown tool {params.name!r}', error=True)

    # NOTE: an object, not a function, so routing hands it the raw ASGI call
    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope['type'] == 'http':
            token = _token(dict(scope.get('headers') or []))
            if not token or await self.service().running(token) is None:
                response = problem_response(
                    Request(scope),
                    401,
                    Code.UNAUTHORIZED,
                    'a running run token is required',
                    headers={'WWW-Authenticate': 'Bearer'},
                )
                await response(scope, receive, send)
                return
        await self.inner(scope, receive, send)
