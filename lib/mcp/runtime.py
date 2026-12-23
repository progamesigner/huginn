"""Scope-bound dynamic sessions with state-only locking and bounded cleanup."""

import asyncio
from collections import Counter
from collections.abc import AsyncGenerator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from fnmatch import fnmatchcase
from typing import TYPE_CHECKING, override

from pydantic import JsonValue
from structlog.stdlib import BoundLogger

from .contracts import MCPClientContract, URLChecker
from .dynamic import (
    DynamicDefinition,
    DynamicMCPPolicy,
    MergeResult,
    credential_for,
    merge,
    validate_url,
)
from .exceptions import (
    DynamicMCPFailure,
    MCPConnectionError,
    MCPConnectionRetired,
    MCPError,
    UnknownMCPServerError,
)
from .metadata import bounded_tool
from .types import MCPServer, MCPToolInfo

if TYPE_CHECKING:
    from .manager import Connector, MCPManager, _Connection


@dataclass(eq=False)
class _Entry:
    agent: str
    scope: str
    definition: DynamicDefinition
    connection: _Connection
    used: float
    users: int = 0
    retired: bool = False
    closing: bool = False
    idle: asyncio.Event = field(default_factory=asyncio.Event)
    callers: set[asyncio.Task[object]] = field(default_factory=set)

    @property
    def key(self) -> tuple[str, str, str]:
        return self.agent, self.scope, self.definition.digest


class DynamicRuntime:
    scopes: dict[tuple[str, str], tuple[DynamicDefinition, ...]]
    scope_used: dict[tuple[str, str], float]
    cooldowns: dict[tuple[str, str, str], float]
    entries: list[_Entry]
    closers: set[asyncio.Task[None]]
    workers: set[asyncio.Task[None]]
    reaper: asyncio.Task[None] | None

    def __init__(
        self,
        manager: MCPManager,
        policy: DynamicMCPPolicy,
        connector: Connector | None,
        logger: BoundLogger,
        check_url: URLChecker | None,
    ) -> None:
        self.manager = manager
        self.policy = policy.model_copy(deep=True)
        self.connector = connector
        self.logger = logger
        self.check_url = check_url
        self.scopes = {}
        self.scope_used = {}
        self.cooldowns = {}
        self.entries = []
        self.closers = set()
        self.workers = set()
        self.lock = asyncio.Lock()
        self.changed = asyncio.Event()
        self.reaper = None
        self.closed = False

    def _checker(self) -> URLChecker:
        if self.check_url is None:
            raise MCPConnectionError('dynamic MCP URL checker is required')
        return self.check_url

    def _drop_scope(self, key: tuple[str, str]) -> None:
        self.scopes.pop(key, None)
        self.scope_used.pop(key, None)
        self.cooldowns = {
            item: until for item, until in self.cooldowns.items() if item[:2] != key
        }
        for entry in self.entries:
            if (entry.agent, entry.scope) == key:
                entry.retired = True
                self._schedule_close(entry)

    async def replace(
        self,
        agent: str,
        scope: str,
        document: Mapping[str, object],
    ) -> MergeResult:
        result = merge(
            self.manager.servers,
            document,
            policy=self.policy,
            agent=agent,
            check_url=self._checker(),
        )
        key = (agent, scope)
        async with self.lock:
            if self.closed:
                raise MCPConnectionError('dynamic MCP runtime is disposed')
            if (
                result.dynamic
                and key not in self.scopes
                and len(self.scopes) >= self.policy.max_scopes
            ):
                idle = [
                    candidate
                    for candidate in self.scopes
                    if not any(
                        entry.users and (entry.agent, entry.scope) == candidate
                        for entry in self.entries
                    )
                ]
                if not idle:
                    raise MCPConnectionError('dynamic MCP scope limit exceeded')
                self._drop_scope(min(idle, key=lambda item: self.scope_used[item]))
            if result.dynamic:
                self.scopes[key] = result.dynamic
                self.scope_used[key] = asyncio.get_running_loop().time()
            else:
                self._drop_scope(key)
            valid = {definition.digest for definition in result.dynamic}
            self.cooldowns = {
                item: until
                for item, until in self.cooldowns.items()
                if item[:2] != key or item[2] in valid
            }
            for entry in self.entries:
                if (
                    entry.agent,
                    entry.scope,
                ) == key and entry.definition not in result.dynamic:
                    entry.retired = True
                    self._schedule_close(entry)
        return result

    def names(self, agent: str, scope: str) -> tuple[str, ...]:
        return tuple(item.name for item in self.scopes.get((agent, scope), ()))

    def _schedule_close(self, entry: _Entry, *, force: bool = False) -> None:
        if entry.closing or (entry.users and not force):
            return
        entry.closing = True
        entry.retired = True
        task = asyncio.create_task(self._close(entry))
        self.closers.add(task)
        task.add_done_callback(self.closers.discard)

    async def _close(self, entry: _Entry) -> None:
        close = asyncio.create_task(entry.connection.aclose())
        workers = {close}
        if entry.connection.task is not None:
            workers.add(entry.connection.task)
        self.workers.update(workers)

        def finished(_: asyncio.Task[None]) -> None:
            if all(task.done() for task in workers):
                self.workers.difference_update(workers)
                if entry in self.entries:
                    self.entries.remove(entry)
                self.changed.set()

        for task in workers:
            task.add_done_callback(finished)
        try:
            _, pending = await asyncio.wait(workers, timeout=self.policy.close_timeout)
        finally:
            for task in workers:
                if not task.done():
                    task.cancel()
        for task in pending:
            task.cancel()

    def _evict(self, now: float) -> None:
        for entry in self.entries:
            if not entry.users and (
                entry.retired or now - entry.used >= self.policy.idle_timeout
            ):
                self._schedule_close(entry)

    async def _reap(self) -> None:
        while True:
            await asyncio.sleep(min(self.policy.idle_timeout, 30.0))
            async with self.lock:
                self._evict(asyncio.get_running_loop().time())

    def _fail(self, entry: _Entry) -> None:
        if (entry.agent, entry.scope) in self.scopes:
            self.cooldowns[entry.key] = (
                asyncio.get_running_loop().time() + self.policy.cooldown
            )
        entry.retired = True

    async def _acquire(self, agent: str, scope: str, name: str) -> _Entry:
        from .manager import _Connection

        key = (agent, scope)
        caller = asyncio.current_task()
        while True:
            wait = False
            async with self.lock:
                if self.closed:
                    raise MCPConnectionError('dynamic MCP runtime is disposed')
                definition = next(
                    (item for item in self.scopes.get(key, ()) if item.name == name),
                    None,
                )
                if definition is None:
                    raise UnknownMCPServerError(
                        'MCP server is not configured for this scope',
                    )
                now = asyncio.get_running_loop().time()
                self.scope_used[key] = now
                if self.cooldowns.get((agent, scope, definition.digest), 0) > now:
                    raise MCPConnectionError('dynamic MCP server is cooling down')
                self._evict(now)
                entry = next(
                    (
                        item
                        for item in self.entries
                        if item.key == (agent, scope, definition.digest)
                        and not item.retired
                        and not item.closing
                    ),
                    None,
                )
                if entry is None:
                    own = [
                        item for item in self.entries if (item.agent, item.scope) == key
                    ]
                    capacity = (
                        own
                        if len(own) >= self.policy.max_servers_per_scope
                        else self.entries
                    )
                    full = (
                        len(own) >= self.policy.max_servers_per_scope
                        or len(self.entries) >= self.policy.max_connections
                    )
                    if full:
                        idle = [
                            item
                            for item in capacity
                            if not item.users and not item.closing
                        ]
                        if idle:
                            self._schedule_close(min(idle, key=lambda item: item.used))
                        elif not any(
                            not item.users and item.closing for item in capacity
                        ):
                            message = (
                                'scope connection limit reached'
                                if capacity is own
                                else 'connection limit reached'
                            )
                            raise MCPConnectionError('dynamic MCP ' + message)
                        self.changed.clear()
                        wait = True
                    else:
                        if self.connector is None:
                            raise MCPConnectionError(
                                'dynamic MCP requires a guarded connector',
                            )
                        credential = credential_for(
                            definition,
                            self.policy,
                            agent,
                            self._checker(),
                        )
                        headers = (
                            {}
                            if credential is None
                            else {
                                credential.header: credential.value.get_secret_value(),
                            }
                        )
                        prefix = '/' if credential is None else credential.path_prefix
                        entry = _Entry(
                            agent,
                            scope,
                            definition,
                            _Connection(
                                MCPServer(name, definition.url, headers, prefix),
                                self.connector,
                                self.logger,
                                self.policy.cooldown,
                                timeout=self.policy.connect_timeout,
                                dynamic=True,
                            ),
                            now,
                        )
                        self.entries.append(entry)
                if not wait and entry is not None:
                    entry.users += 1
                    entry.idle.clear()
                    if caller is not None:
                        entry.callers.add(caller)
                    if self.reaper is None:
                        self.reaper = asyncio.create_task(self._reap())
            if not wait and entry is not None:
                return entry
            async with asyncio.timeout(self.policy.connect_timeout):
                await self.changed.wait()

    @asynccontextmanager
    async def lease(
        self,
        agent: str,
        scope: str,
        name: str,
        *,
        deadline: asyncio.Timeout,
    ) -> AsyncGenerator[_Entry]:
        caller = asyncio.current_task()
        while True:
            entry = await self._acquire(agent, scope, name)
            try:
                try:
                    await entry.connection.ensure()
                except MCPConnectionRetired:
                    entry.retired = True
                    continue
                yield entry
                return
            except DynamicMCPFailure, TimeoutError:
                self._fail(entry)
                raise
            except asyncio.CancelledError:
                if deadline.expired():
                    self._fail(entry)
                elif not entry.connection.connected:
                    entry.retired = True
                    entry.connection.request_stop()
                raise
            finally:
                # NOTE: release before any await, so repeated cancellation cannot strand a lease.
                entry.users -= 1
                entry.used = asyncio.get_running_loop().time()
                if caller is not None:
                    entry.callers.discard(caller)
                if not entry.users:
                    entry.idle.set()
                    if entry.retired:
                        self._schedule_close(entry)

    async def tools(self, entry: _Entry) -> tuple[MCPToolInfo, ...]:
        rules = self.policy.hosts[
            validate_url(entry.definition.url, self.policy, self._checker()).host
        ]
        async with asyncio.timeout(self.policy.connect_timeout):
            tools = await entry.connection.list_tools()
        counts = Counter(tool.name for tool in tools)
        if any(count > 1 for count in counts.values()):
            self.logger.warning('Dynamic MCP server supplied duplicate tool names')
        accepted = []
        for tool in tools[: rules.max_tools]:
            if (
                counts[tool.name] != 1
                or tool.name not in entry.definition.allow
                or not any(fnmatchcase(tool.name, pattern) for pattern in rules.allow)
            ):
                continue
            if info := bounded_tool(tool, entry.definition, rules):
                accepted.append(
                    replace(
                        info,
                        agent=entry.agent,
                        scope=entry.scope,
                        server_url=entry.definition.url,
                    ),
                )
        return tuple(accepted)

    async def dispose(self) -> None:
        self.closed = True
        self.scopes.clear()
        self.scope_used.clear()
        self.cooldowns.clear()
        if self.reaper is not None:
            self.reaper.cancel()
        for entry in self.entries:
            entry.retired = True
            self._schedule_close(entry)
        cleanup = min(0.05, self.policy.shutdown_timeout / 5)
        try:
            async with asyncio.timeout(self.policy.shutdown_timeout - cleanup):
                await asyncio.gather(
                    *(entry.idle.wait() for entry in self.entries if entry.users),
                )
                if self.closers:
                    await asyncio.wait(self.closers)
        except TimeoutError:
            pass
        for entry in self.entries:
            for caller in entry.callers:
                caller.cancel()
            if entry.connection.task is not None:
                entry.connection.task.cancel()
            self._schedule_close(entry, force=True)
        tasks = {*self.closers, *self.workers}
        if self.reaper is not None:
            tasks.add(self.reaper)
        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=cleanup)
            for task in pending:
                task.cancel()
        self.reaper = None


class ScopedMCPClient(MCPClientContract):
    def __init__(self, runtime: DynamicRuntime, agent: str, scope: str) -> None:
        self.runtime = runtime
        self.agent = agent
        self.scope = scope

    @property
    def servers(self) -> tuple[str, ...]:
        return (
            *self.runtime.manager.connections,
            *self.runtime.names(self.agent, self.scope),
        )

    async def _call(
        self,
        server: str,
        tool: str,
        arguments: Mapping[str, JsonValue],
        *,
        structured: bool = False,
        complete: bool = False,
        expected: tuple[str | None, str | None] | None = None,
    ) -> str:
        manager = self.runtime.manager
        if server in manager.connections:
            connection = manager._connection(server)
            await connection.ensure()
            return await connection.call_tool(
                tool,
                arguments,
                structured=structured,
                complete=complete,
            )
        try:
            async with asyncio.timeout(self.runtime.policy.call_timeout) as deadline:
                async with self.runtime.lease(
                    self.agent,
                    self.scope,
                    server,
                    deadline=deadline,
                ) as entry:
                    infos = {
                        info.name: info for info in await self.runtime.tools(entry)
                    }
                    info = infos.get(tool)
                    if info is None:
                        raise MCPConnectionError(
                            'dynamic MCP tool is not allowed or not offered',
                        )
                    if (
                        expected is not None
                        and (info.definition_digest, info.schema_digest) != expected
                    ):
                        raise MCPConnectionError(
                            'dynamic MCP definition or schema changed',
                        )
                    output = await entry.connection.call_tool(
                        tool,
                        arguments,
                        structured=structured,
                        complete=complete,
                    )
                    rules = self.runtime.policy.hosts[
                        validate_url(
                            entry.definition.url,
                            self.runtime.policy,
                            self.runtime._checker(),
                        ).host
                    ]
                    if len(output.encode()) > rules.max_result_bytes:
                        raise MCPConnectionError(
                            'dynamic MCP result exceeded its size limit',
                        )
                    return output
        except TimeoutError:
            raise MCPConnectionError('dynamic MCP call timed out') from None

    @override
    async def call_tool(
        self,
        server: str,
        tool: str,
        arguments: Mapping[str, JsonValue],
    ) -> str:
        return await self._call(server, tool, arguments)

    @override
    async def call_tool_result(
        self,
        server: str,
        tool: str,
        arguments: Mapping[str, JsonValue],
    ) -> str:
        return await self._call(server, tool, arguments, structured=True)

    @override
    async def call_tool_for_model(
        self,
        server: str,
        tool: str,
        arguments: Mapping[str, JsonValue],
    ) -> str:
        return await self._call(server, tool, arguments, complete=True)

    @override
    async def list_tools(self, server: str) -> tuple[MCPToolInfo, ...]:
        if server in self.runtime.manager.connections:
            return await self.runtime.manager.list_tools(server)
        try:
            async with asyncio.timeout(self.runtime.policy.connect_timeout) as deadline:
                async with self.runtime.lease(
                    self.agent,
                    self.scope,
                    server,
                    deadline=deadline,
                ) as entry:
                    return await self.runtime.tools(entry)
        except TimeoutError:
            raise MCPConnectionError('dynamic MCP discovery timed out') from None

    async def call_verified(
        self,
        info: MCPToolInfo,
        arguments: Mapping[str, JsonValue],
    ) -> str:
        if info.agent != self.agent or info.scope != self.scope:
            raise MCPConnectionError(
                'dynamic MCP approval belongs to another agent or scope',
            )
        if (
            info.server is None
            or info.definition_digest is None
            or info.schema_digest is None
        ):
            raise MCPConnectionError(
                'verified calls require dynamic tool identity and digests',
            )
        if info.server in self.runtime.manager.connections:
            raise MCPConnectionError(
                'verified dynamic call cannot target a static server',
            )
        return await self._call(
            info.server,
            info.name,
            arguments,
            expected=(info.definition_digest, info.schema_digest),
            complete=True,
        )

    async def discover_dynamic(self) -> Mapping[str, tuple[MCPToolInfo, ...]]:
        collected = dict[str, tuple[MCPToolInfo, ...]]()

        async def discover(name: str) -> None:
            try:
                collected[name] = await self.list_tools(name)
            except MCPError, ValueError, TypeError, RecursionError:
                self.runtime.logger.warning('Dynamic MCP discovery failed')

        try:
            async with asyncio.timeout(self.runtime.policy.discovery_timeout):
                async with asyncio.TaskGroup() as tasks:
                    for name in self.runtime.names(self.agent, self.scope):
                        tasks.create_task(discover(name))
        except TimeoutError:
            pass
        return collected

    @override
    def unavailable(self) -> tuple[str, ...]:
        return self.runtime.manager.unavailable()
