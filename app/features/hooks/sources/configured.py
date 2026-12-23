import asyncio
import hashlib
import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import override

from pydantic import JsonValue

from app.core.history import external_content
from app.features.agents.config import AgentConfig
from app.features.agents.contracts import (
    EventHooks,
    HookHarvest,
    HookSource,
    ToolGate,
    ToolIdentity,
)
from app.features.agents.entities import TurnScope, resolve_bindings
from app.features.hooks.config import (
    DocumentHooksConfig,
    HookConfig,
    HookEvent,
    HTTPHookConfig,
    MCPHookConfig,
    ShellHookConfig,
)
from app.features.hooks.document import EVENT_ARGUMENT, merge
from app.features.hooks.entities import (
    DocumentHTTPHook,
    DocumentMCPHook,
    EffectiveHook,
)
from app.features.permissions.entities import CONFIG_TOOL, matches
from lib.concurrency import TaskSupervisor
from lib.http import HTTPClientContract
from lib.mcp import MCPClientContract
from lib.observability import Logger
from lib.temporal import ClockContract

from . import http, mcp, pinned, shell

# NOTE: what one turn spends on document hooks in all, and how much text they add
_DOCUMENT_BUDGET = 10
_DOCUMENT_CACHE = 256
_PER_HOOK_CHARS = 4000
_TOTAL_CHARS = 8000
_REASON_CHARS = 500
# NOTE: every hook reply is cut at this size, so one this long cannot be trusted whole
_REPLY_LIMIT = 64 * 1024
# NOTE: all a document's hook learns of a call unless huginn.yaml allows content
_EVENT_NAMES = ('event', 'tool')

type _Key = tuple[object, ...]
# NOTE: the hooks documents of everyone in the turn
type HookDocuments = Callable[[TurnScope], Awaitable[Sequence[JsonValue]]]


async def no_documents(_scope: TurnScope) -> tuple[JsonValue, ...]:
    return ()


class _HookUnavailableError(Exception):
    pass


@dataclass(frozen=True)
class _Cached:
    content: str
    expires_at: datetime | None


class ConfiguredHookSource(HookSource, EventHooks):
    cache: dict[_Key, _Cached]
    locks: dict[_Key, asyncio.Lock]

    def __init__(
        self,
        configs: Mapping[str, HookConfig],
        client: MCPClientContract,
        http_client: HTTPClientContract,
        clock: ClockContract,
        *,
        logger: Logger,
        agents: Callable[[str], AgentConfig | None] = lambda _: None,
        allowed: DocumentHooksConfig | None = None,
        documents: HookDocuments = no_documents,
        gate: Callable[[], ToolGate | None] = lambda: None,
        fetch: pinned.DocumentFetch = pinned.fetch,
    ) -> None:
        self.configs = configs
        self.client = client
        self.http = http_client
        self.clock = clock
        self.logger = logger.bind(component='hooks')
        self.agents = agents
        self.allowed = allowed or DocumentHooksConfig()
        self.documents = documents
        self.gate = gate
        self.fetch = fetch
        self.cache = {}
        self.locks = {}
        self.background = TaskSupervisor(logger=self.logger)

    async def dispose(self) -> None:
        await self.background.dispose()

    async def _effective(
        self,
        agent: AgentConfig,
        scope: TurnScope,
        event: HookEvent,
    ) -> tuple[tuple[EffectiveHook, ...], tuple[str, ...]]:
        """The hooks of one event, and whatever could not be loaded and may block."""
        documents = ()
        unread = ()
        [result] = await asyncio.gather(self.documents(scope), return_exceptions=True)
        if isinstance(result, BaseException):
            if not isinstance(result, Exception):
                raise result
            self.logger.warning('Could not read hook documents')
            unread = ('the hooks document',)
        else:
            documents = tuple(result)
        merged = merge(
            self.configs,
            tuple(dict.fromkeys(agent.hooks)),
            self.allowed,
            agent.mcp,
            documents,
        )
        if merged.rejected:
            self.logger.warning(
                'Left out %d document hooks that huginn.yaml does not permit',
                len(merged.rejected),
            )
        return (
            tuple(item for item in merged.hooks if item.hook.event == event),
            (*unread, *merged.unloaded),
        )

    @override
    async def collect(self, agent: AgentConfig, scope: TurnScope) -> HookHarvest:
        contents = []
        external = []
        unreachable = []
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _DOCUMENT_BUDGET
        room = _TOTAL_CHARS
        items, _ = await self._effective(agent, scope, 'turn')
        for item in items:
            name, config = item.name, item.hook
            bound = resolve_bindings({}, config.bind, scope)
            if bound is None:
                self.logger.info(
                    'Hook %s skipped; bound keys unavailable: %s',
                    name,
                    ', '.join(sorted(config.bind)),
                )
                continue
            try:
                if not item.from_document:
                    content = await self._guarded(self._load(agent, item, scope, bound))
                else:
                    async with asyncio.timeout_at(deadline):
                        content = await self._guarded(
                            self._load(agent, item, scope, bound),
                        )
            except _HookUnavailableError, TimeoutError:
                self.logger.warning('Hook %s unavailable (kind=%s)', name, config.kind)
                unreachable.append(name)
                continue
            if not content:
                continue
            if not item.from_document:
                contents.append(content)
            elif room > 0:
                content = content[: min(_PER_HOOK_CHARS, room)]
                room -= len(content)
                external.append(external_content('hook', content))
        return HookHarvest(
            content='\n\n'.join(contents) or None,
            unreachable=tuple(unreachable),
            external=tuple(external),
        )

    async def _guarded(self, loading: Awaitable[str]) -> str:
        [result] = await asyncio.gather(loading, return_exceptions=True)
        if isinstance(result, BaseException):
            if not isinstance(result, Exception):
                raise result
            # NOTE: the cause stays out of the log; a hook error can echo private state
            raise _HookUnavailableError from result
        return result

    async def _load(
        self,
        agent: AgentConfig,
        item: EffectiveHook,
        scope: TurnScope,
        bound: Mapping[str, JsonValue],
    ) -> str:
        values = tuple(
            sorted(
                (key, json.dumps(value, sort_keys=True)) for key, value in bound.items()
            ),
        )
        key = tuple[object, ...]((item.name, values))
        if item.from_document:
            # NOTE: a document's answer is never shared across agents, people or chats
            key = (
                'document',
                scope.agent,
                scope.channel,
                scope.chat,
                scope.account,
                scope.memory_scope,
                hashlib.sha256(item.hook.model_dump_json().encode()).hexdigest(),
                values,
            )
        async with self.locks.setdefault(key, asyncio.Lock()):
            now = self.clock.now()
            self.cache = {
                cached: value
                for cached, value in self.cache.items()
                if value.expires_at is None or value.expires_at > now
            }
            if entry := self.cache.get(key):
                return entry.content
            content = await self._call(agent, item, scope, bound, None)
            ttl = item.hook.cache_ttl
            expires = (
                self.clock.now() + timedelta(seconds=ttl) if ttl is not None else None
            )
            if item.from_document:
                stale = [k for k in self.cache if k[0] == 'document']
                for oldest in stale[: max(0, len(stale) - _DOCUMENT_CACHE + 1)]:
                    del self.cache[oldest]
                    self.locks.pop(oldest, None)
            self.cache[key] = _Cached(content, expires)
            return content

    async def _call(
        self,
        agent: AgentConfig,
        item: EffectiveHook,
        scope: TurnScope,
        bound: Mapping[str, JsonValue],
        event: dict[str, JsonValue] | None,
    ) -> str:
        """One call of a hook, straight to its client, so it can trigger no hook."""
        extra = {} if event is None else {EVENT_ARGUMENT: event}
        match item.hook:
            case MCPHookConfig() as config:
                async with asyncio.timeout(config.timeout):
                    if event is None:
                        return await mcp.read(self.client, config, bound)
                    return await mcp.call(self.client, config, {**bound, **extra})
            case HTTPHookConfig() as config:
                return await http.read(self.http, config, bound, event)
            case ShellHookConfig() as config:
                return await shell.read(config, bound, event)
            case DocumentHTTPHook() as hook:
                params = {name: str(value) for name, value in bound.items()}
                return await self.fetch(hook.url, params, hook.timeout)
            case DocumentMCPHook() as hook:
                return await self._document_tool(agent, hook, scope, {**bound, **extra})

    async def _document_tool(
        self,
        agent: AgentConfig,
        hook: DocumentMCPHook,
        scope: TurnScope,
        added: Mapping[str, JsonValue],
    ) -> str:
        if f'mcp__{hook.server}__{hook.tool}' in scope.denied_tools:
            raise _HookUnavailableError
        gate = self.gate()
        identity = ToolIdentity(hook.server, hook.tool)
        if gate is not None and await gate.decide((identity,), scope) != 'allow':
            # NOTE: a tool that is denied or needs approval never runs as a hook
            raise _HookUnavailableError
        ref = agent.mcp[hook.server]
        supplied = resolve_bindings(ref.inject, ref.bind, scope)
        if supplied is None:
            raise _HookUnavailableError
        async with asyncio.timeout(hook.timeout):
            return mcp.content(
                await self.client.call_tool(
                    hook.server,
                    hook.tool,
                    {**hook.arguments, **added, **supplied},
                ),
                raw=EVENT_ARGUMENT in added,
            )

    async def _run_event(
        self,
        event: HookEvent,
        identities: Sequence[ToolIdentity],
        scope: TurnScope,
        payload: dict[str, JsonValue],
    ) -> str | None:
        """Run an event's hooks in order; the reason to block, if one gives it."""
        agent = self.agents(scope.agent)
        if agent is None:
            return None
        # NOTE: or a document's own hook could stop the person from repairing it
        repairs = ToolIdentity(None, CONFIG_TOOL) in identities
        items, unloaded = await self._effective(agent, scope, event)
        if event == 'before_tool' and unloaded and not repairs:
            return f'{unloaded[0]} could not be loaded, so this call is blocked'
        for item in items:
            if item.from_document and repairs:
                continue
            if identities and not any(
                matches(pattern, identity)
                for pattern in item.hook.tools
                for identity in identities
            ):
                continue
            bound = resolve_bindings({}, item.hook.bind, scope)
            try:
                if bound is None:
                    raise _HookUnavailableError
                sent = payload
                if item.from_document and not self.allowed.event_content:
                    sent = {k: v for k, v in payload.items() if k in _EVENT_NAMES}
                output = await self._guarded(
                    self._call(agent, item, scope, bound, sent),
                )
                reason = _verdict(output) if event == 'before_tool' else None
            except _HookUnavailableError:
                self.logger.warning(
                    'Hook %s unavailable (kind=%s)',
                    item.name,
                    item.hook.kind,
                )
                if event == 'before_tool' and item.hook.on_error == 'block':
                    return f'hook {item.name!r} could not check this call'
                continue
            if reason is not None:
                if item.from_document:
                    reason = external_content('hook', reason)
                return f'hook {item.name!r} blocked this call: {reason}'
        return None

    @override
    async def before_tool(
        self,
        identities: Sequence[ToolIdentity],
        arguments: str,
        scope: TurnScope,
    ) -> str | None:
        return await self._run_event(
            'before_tool',
            identities,
            scope,
            _payload('before_tool', identities, scope, arguments=arguments),
        )

    @override
    def after_tool(
        self,
        identities: Sequence[ToolIdentity],
        arguments: str,
        result: str,
        error: bool,
        scope: TurnScope,
    ) -> None:
        payload = _payload(
            'after_tool',
            identities,
            scope,
            arguments=arguments,
            result=result,
            error=error,
        )
        self.background.spawn(
            self._after('after_tool', identities, scope, payload),
        )

    @override
    def after_reply(self, reply: str, scope: TurnScope) -> None:
        payload = _payload('after_reply', (), scope, reply=reply)
        self.background.spawn(self._after('after_reply', (), scope, payload))

    async def _after(
        self,
        event: HookEvent,
        identities: Sequence[ToolIdentity],
        scope: TurnScope,
        payload: dict[str, JsonValue],
    ) -> None:
        await self._run_event(event, identities, scope, payload)


def _payload(
    event: HookEvent,
    identities: Sequence[ToolIdentity],
    scope: TurnScope,
    **fields: JsonValue,
) -> dict[str, JsonValue]:
    payload = dict[str, JsonValue](event=event, agent=scope.agent, **fields)
    if identities:
        first = identities[0]
        payload['tool'] = (
            first.tool if first.server is None else f'mcp__{first.server}__{first.tool}'
        )
    return payload


def _verdict(output: str) -> str | None:
    """A guard's reason to block, or None to allow, however a server wraps its reply.

    An empty reply or `{"decision": "allow"}` allows. Anything else that is not a
    block, and any reply too long to have arrived whole, is a failure of the hook.
    """
    if len(output.encode()) >= _REPLY_LIMIT:
        raise _HookUnavailableError
    if not output.strip():
        return None
    try:
        data = json.loads(output)
        if isinstance(data, dict) and 'decision' not in data:
            inner = data.get('rendered', data.get('content'))
            if isinstance(inner, str):
                if not inner.strip():
                    return None
                data = json.loads(inner)
    except ValueError:
        raise _HookUnavailableError from None
    decision = data.get('decision') if isinstance(data, dict) else None
    if decision == 'allow':
        return None
    if not isinstance(data, dict) or decision != 'block':
        raise _HookUnavailableError
    reason = data.get('reason')
    return reason[:_REASON_CHARS] if isinstance(reason, str) else 'no reason given'
