"""People's config documents over a real store, approvals and a fake library."""

import asyncio
import json
from collections.abc import Mapping
from typing import override
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from pydantic import JsonValue
from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError

from app.core.config.registry import HuginnConfig
from app.features.agents.config import AGENTS
from app.features.agents.contracts import GuardedTool, ToolCall
from app.features.agents.entities import TurnScope
from app.features.agents.exceptions import ToolRefusedError
from app.features.assets.config import ASSETS, AssetsConfig
from app.features.assets.services import AssetsService
from app.features.hooks.config import DocumentHooksConfig
from app.features.hooks.entities import cleaned_hooks
from app.features.hooks.providers import hook_documents
from app.features.hooks.sources.configured import ConfiguredHookSource
from app.features.identities.contracts import IdentityResolutionServiceContract
from app.features.identities.entities import User
from app.features.permissions.documents import (
    DocumentService,
    cleaned_permissions,
    policy_documents,
)
from app.features.permissions.entities import CONFIG_TOOL, DocumentKey, PersonalDocument
from app.features.permissions.providers import cleaned_mcp
from app.features.permissions.repositories import DocumentRepository
from app.features.permissions.services import PermissionGate, ServerInfo
from app.features.permissions.sources.sqlalchemy import ConfigDocumentRecord
from app.features.permissions.tools import ConfigDocumentToolSource
from lib.guid import GUIDManager
from tests.helpers.clock import FakeClock
from tests.helpers.logging import make_logger
from tests.integration.app.features.interactions.test_approvals_pg import _Ask, ask
from tests.unit.app.features.agents.test_tool_assembly import EchoTool
from tests.unit.app.features.assets.test_documents import (
    _WRITES,
    Vault,
    _block,
    _muninn_source,
)

__all__ = ('ask',)
pytestmark = [pytest.mark.integration, pytest.mark.usefixtures('_migrated')]

PATH = 'Agents/@/config/permissions.md'
MCP_PATH = 'Agents/@/config/mcp.md'
DENY = '{"rules": [{"tool": "echo", "action": "deny"}]}'
ALLOW = '{"rules": [{"tool": "echo", "action": "allow"}]}'


class SlowVault(Vault):
    """Holds the next read open until released."""

    hold: asyncio.Event | None = None
    reached: asyncio.Event

    @override
    async def call_tool(
        self,
        server: str,
        tool: str,
        arguments: Mapping[str, JsonValue],
    ) -> str:
        found = await super().call_tool(server, tool, arguments)
        if tool == 'cat' and (hold := self.hold) is not None:
            self.hold = None
            self.reached.set()
            await hold.wait()
        return found


class Home:
    """One replica; another over the same database and library is a restart."""

    def __init__(
        self,
        ask: _Ask,
        vault: Vault | None = None,
        *,
        people: Mapping[UUID, str] | None = None,
        **source: JsonValue,
    ) -> None:
        self.ask = ask
        self.vault = vault or Vault()
        self.user = ask.account.hex
        settings = AssetsConfig.model_validate(
            {'sources': {'default': {**_muninn_source(**_WRITES), **source}}},
        )
        agents = AGENTS.model.model_validate(
            {'scout': {'description': 'd', 'use': ('p/m',)}},
        )
        config = HuginnConfig({ASSETS.key: settings, AGENTS.key: agents})
        identities = AsyncMock(spec=IdentityResolutionServiceContract)

        async def find(account: UUID) -> User | None:
            name = (people or {}).get(account)
            if name is None:
                return None
            return User(
                id=account,
                handle=name,
                display_name=name,
                memory_scope=name,
                exclusive_bindings=(('muninn', 'user'),),
            )

        identities.find_by_id.side_effect = find
        logger = make_logger()
        assets = AssetsService(settings, self.vault, FakeClock(), logger=logger)
        self.store = DocumentRepository(
            lambda: ask.database,
            GUIDManager(),
            FakeClock(),
        )
        self.documents = DocumentService(
            lambda: config,
            lambda: assets,
            self.store,
            lambda: identities,
            {
                'permissions': cleaned_permissions,
                'hooks': cleaned_hooks,
                'mcp': cleaned_mcp,
            },
            logger=logger,
        )
        self.gate = PermissionGate(
            ask.gate.policy,
            ask.gate.interactions,
            ask.gate.approvals,
            lambda _: ServerInfo(),
            logger=logger,
            documents=policy_documents(self.documents),
        )
        self.agent = agents.root['scout']
        self.fetch = AsyncMock(
            return_value='{"decision": "block", "reason": "not today"}',
        )
        self.hooks = ConfiguredHookSource(
            {},
            self.vault,
            AsyncMock(),
            FakeClock(),
            logger=logger,
            agents=lambda _: self.agent,
            allowed=DocumentHooksConfig(http_hosts=('hooks.example',)),
            documents=hook_documents(self.documents),
            gate=lambda: self.gate,
            fetch=self.fetch,
        )

    def put(self, content: str | None, path: str = PATH, user: str = '') -> None:
        key = user or self.user, path
        if content is None:
            self.vault.notes.pop(key, None)
        else:
            self.vault.notes[key] = _block(content)
        self.documents.recent.clear()

    def scope(self, **changes: object) -> TurnScope:
        scope = TurnScope(
            actor='person',
            agent='scout',
            channel='assistant',
            chat=str(self.ask.account),
            account=str(self.ask.account),
            memory_scope=self.user,
            exclusive_bindings=(('muninn', 'user'),),
            participants=(str(self.ask.account),),
        )
        return scope.model_copy(update=changes)

    async def echo(self, **changes: object) -> str:
        """What a guarded tool call is told; `ran` when it was admitted."""
        call = ToolCall('echo', EchoTool(), '{"text": "x"}', self.scope(**changes))
        try:
            await self.gate.admit(call)
        except ToolRefusedError as refused:
            return str(refused)
        return 'ran'

    async def guarded(self, name: str = 'echo', body: str = '{"text": "x"}') -> str:
        """A call through the gate and the hooks, as a turn makes it."""
        source = ConfigDocumentToolSource(
            self.documents,
            self.gate,
            logger=make_logger(),
        )
        own = dict((await source.collect(self.agent, self.scope())).tools)
        tool = own.get(name, EchoTool())
        guarded = GuardedTool(name, tool, self.gate, self.scope(), self.hooks)
        try:
            return str(await guarded.invoke(body))
        except ToolRefusedError as refused:
            return str(refused)

    async def one(self) -> PersonalDocument:
        self.documents.recent.clear()
        [document] = await self.documents.read('permissions', self.scope())
        return document

    async def edit(self, scope: TurnScope | None = None, /, **arguments: str) -> str:
        """One call of the edit tool, through the gate like any other call."""
        scope = scope or self.scope()
        source = ConfigDocumentToolSource(
            self.documents,
            self.gate,
            logger=make_logger(),
        )
        harvest = await source.collect(self.agent, scope)
        [(name, tool)] = harvest.tools
        body = json.dumps({'kind': 'permissions', **arguments})
        try:
            await self.gate.admit(ToolCall(name, tool, body, scope))
            return str(await tool.invoke(body))
        except ToolRefusedError as refused:
            return str(refused)

    async def version(self, kind: str = 'permissions') -> str:
        return str(json.loads(await self.edit(kind=kind, action='read'))['version'])

    async def row(self) -> ConfigDocumentRecord | None:
        async with self.ask.database.session() as session:
            return await session.scalar(
                select(ConfigDocumentRecord).filter_by(
                    scope=(await self.one()).key.scope,
                    kind='permissions',
                    path=PATH,
                ),
            )


async def test_a_document_tightens_and_widens_without_a_card(ask: _Ask) -> None:
    home = Home(ask)
    assert await home.echo() == 'ran'
    home.put(DENY)
    assert 'denied by the permission policy' in await home.echo()
    home.put(ALLOW)
    assert await home.echo() == 'ran'
    assert await ask.cards() == ()


async def test_a_vanished_restriction_survives_a_restart(ask: _Ask) -> None:
    home = Home(ask)
    home.put(DENY)
    await home.echo()
    home.put(None)
    for replica in (home, Home(ask, home.vault)):
        refusal = await replica.echo()
        assert 'is missing, and its last valid copy still applies' in refusal
        assert "action 'remove'" in refusal
        assert PATH in refusal


@pytest.mark.parametrize('broken', ['not json', '{"rules": [{"tool": 1}]}', None])
async def test_a_broken_document_falls_back_or_refuses(
    ask: _Ask,
    broken: str | None,
) -> None:
    fresh = Home(ask)
    fresh.put('{"rules": "all"}')
    assert 'is invalid, and no valid copy of it exists' in await fresh.echo()
    fresh.put(ALLOW)
    assert await fresh.echo() == 'ran'

    after = Home(ask, fresh.vault)
    if broken is None:
        after.vault.notes[after.user, PATH] = OSError('down')
    else:
        after.put(broken)
    assert (await after.one()).state == 'kept'
    assert await after.echo() == 'ran'


async def test_a_vanished_document_that_only_allowed_stays_gone(ask: _Ask) -> None:
    home = Home(ask)
    home.put(ALLOW)
    await home.echo()
    home.put(None)
    assert (await home.one()).state == 'absent'
    row = await home.row()
    assert row is not None
    assert (row.value, row.version) == (None, None)
    assert (await Home(ask, home.vault).one()).state == 'absent'


async def test_another_configured_path_starts_afresh(ask: _Ask) -> None:
    home = Home(ask)
    home.put(DENY)
    await home.echo()
    home.put(None)
    moved = Home(ask, home.vault, documents={'permissions': 'Agents/new.json'})
    assert await moved.echo() == 'ran'
    assert 'missing' in await Home(ask, home.vault).echo()


@pytest.mark.parametrize('value', [[1], {'rules': 'x'}, {'rules': [{'tool': 'a'}]}])
async def test_a_corrupt_row_refuses_tools(ask: _Ask, value: JsonValue) -> None:
    home = Home(ask)
    home.put(DENY)
    await home.echo()
    home.put(None)
    scope = (await home.one()).key.scope
    async with ask.database.transaction() as session:
        await session.execute(
            update(ConfigDocumentRecord).filter_by(scope=scope).values(value=value),
        )
    refusal = await Home(ask, home.vault).echo()
    assert 'is missing, and no valid copy of it exists' in refusal


async def test_a_store_that_fails_refuses_tools_and_logs_no_content(
    ask: _Ask,
    caplog: pytest.LogCaptureFixture,
) -> None:
    home = Home(ask)
    home.put('{"rules": [{"tool": "private-name", "action": "allow"}]}')
    home.documents.store = AsyncMock(spec=DocumentRepository)
    home.documents.store.find.side_effect = OSError('private-name')
    assert 'is unreadable' in await home.echo()
    assert 'private-name' not in caplog.text


async def test_a_slow_older_read_never_replaces_a_newer_copy(ask: _Ask) -> None:
    vault = SlowVault()
    slow, fast = Home(ask, vault), Home(ask, vault)
    slow.put(ALLOW)
    vault.reached, vault.hold = asyncio.Event(), (release := asyncio.Event())
    old = asyncio.create_task(slow.one())
    await vault.reached.wait()
    fast.put(DENY)
    assert (await fast.one()).value == json.loads(DENY)
    release.set()
    # The old read notices that it lost and reads again.
    assert (await old).value == json.loads(DENY)
    row = await fast.row()
    assert row is not None
    assert row.value == json.loads(DENY)


async def test_replicas_that_start_together_store_one_row(ask: _Ask) -> None:
    vault = Vault()
    homes = [Home(ask, vault) for _ in range(6)]
    homes[0].put(DENY)
    found = await asyncio.gather(*(home.one() for home in homes))
    assert {item.state for item in found} == {'valid'}
    async with ask.database.session() as session:
        rows = await session.scalars(
            select(ConfigDocumentRecord).filter_by(scope=found[0].key.scope),
        )
        assert [row.revision for row in rows] == [1]


async def test_everyone_in_the_turn_keeps_their_own_limits(ask: _Ask) -> None:
    ann, bob = uuid4(), uuid4()
    home = Home(ask, people={ann: 'ann', bob: 'bob'})
    home.put(DENY, user='bob')
    mixed = {'account': None, 'memory_scope': None, 'exclusive_bindings': ()}
    both = {**mixed, 'participants': (str(ann), str(bob))}
    assert 'denied' in await home.echo(**both)
    # One linked person beside someone without an account loses no limit either.
    assert 'denied' in await home.echo(**mixed, participants=(str(bob),))
    assert await home.echo(**mixed, participants=(str(ann),)) == 'ran'
    unknown = await home.echo(**mixed, participants=(str(uuid4()),))
    assert 'denied' in unknown

    source = ConfigDocumentToolSource(home.documents, home.gate, logger=make_logger())
    harvest = await source.collect(home.agent, home.scope(**both))
    assert not harvest.tools


async def test_tightening_applies_at_once_and_loosening_waits(ask: _Ask) -> None:
    home = Home(ask)
    assert 'changed' in await home.edit(
        action='write',
        version=await home.version(),
        content=DENY,
    )
    assert 'denied' in await home.echo()

    loosen = dict[str, str](
        {'action': 'write', 'version': await home.version(), 'content': ALLOW},
    )
    assert 'waits for the person' in await home.edit(**loosen)
    assert 'denied' in await home.echo()
    [card] = await ask.cards()
    assert PATH in card.prompt
    await ask.press()
    assert 'changed' in await home.edit(**loosen)
    assert await home.echo() == 'ran'


async def test_a_rejected_or_stale_change_writes_nothing(ask: _Ask) -> None:
    home = Home(ask)
    home.put(DENY)
    loosen = dict[str, str](
        {'action': 'write', 'version': await home.version(), 'content': ALLOW},
    )
    await home.edit(**loosen)
    await ask.press(1)
    assert 'waits for the person' in await home.edit(**loosen)
    await ask.press()
    home.put('{"rules": [{"tool": "echo", "action": "ask"}]}')
    writes = len(home.vault.writes)
    assert 'is stale' in await home.edit(**loosen)
    assert len(home.vault.writes) == writes


async def test_a_write_loses_to_a_change_it_has_not_seen(ask: _Ask) -> None:
    home = Home(ask)
    home.put(ALLOW)
    version = await home.version()
    newer = _block('{"rules": [{"tool": "echo", "action": "ask"}]}')
    home.vault.notes[home.user, PATH] = newer
    told = await home.edit(action='write', version=version, content=DENY)
    assert 'nothing was written' in told
    assert home.vault.notes[home.user, PATH] == newer


async def test_an_unattended_turn_tightens_but_never_loosens(ask: _Ask) -> None:
    home = Home(ask)
    alone = home.scope(account=None, participants=())
    version = await home.version()
    added = await home.edit(alone, action='write', version=version, content=DENY)
    assert 'changed' in added
    version = await home.version()
    refused = await home.edit(alone, action='remove', version=version)
    assert 'no single linked account' in refused
    assert await ask.cards() == ()


async def test_a_missing_document_that_denies_everything_can_be_removed(
    ask: _Ask,
) -> None:
    home = Home(ask)
    home.put('{"rules": [{"tool": "*", "action": "deny"}]}')
    await home.echo()
    home.put(None)
    assert 'is missing' in await home.echo()
    remove = dict[str, str]({'action': 'remove', 'version': await home.version()})
    assert 'waits for the person' in await home.edit(**remove)
    assert 'is missing' in await home.echo()
    await ask.press()
    assert 'changed' in await home.edit(**remove)
    assert await home.echo() == 'ran'
    assert await Home(ask, home.vault).echo() == 'ran'


async def test_a_lost_copy_can_still_be_removed(ask: _Ask) -> None:
    home = Home(ask)
    home.put(DENY)
    scope = (await home.one()).key.scope
    home.put(None)
    async with ask.database.transaction() as session:
        await session.execute(
            update(ConfigDocumentRecord).filter_by(scope=scope).values(value=[1]),
        )
    remove = dict[str, str]({'action': 'remove', 'version': await home.version()})
    assert 'waits for the person' in await home.edit(**remove)
    await ask.press()
    assert 'changed' in await home.edit(**remove)
    assert await home.echo() == 'ran'


async def test_huginn_yaml_still_wins_over_the_edit_tool(ask: _Ask) -> None:
    home = Home(ask)
    rule = {'tool': CONFIG_TOOL, 'action': 'deny'}
    policy = ask.gate.policy()
    ceiling = policy.model_validate({'ceiling': (rule,)})
    home.gate.policy = lambda: ceiling
    assert 'denied' in await home.edit(action='read')


async def test_a_server_change_shows_its_diff_and_stores_no_secret(ask: _Ask) -> None:
    home = Home(ask)
    server = {'url': 'https://mcp.example/mcp', 'credential': 'team'}
    write = dict[str, str](
        {
            'kind': 'mcp',
            'action': 'write',
            'version': await home.version('mcp'),
            'content': json.dumps({'mcpServers': {'notes': server}}),
        },
    )
    assert 'waits for the person' in await home.edit(**write)
    [card] = await ask.cards()
    assert 'https://mcp.example/mcp' in card.prompt
    await ask.press()
    assert 'changed' in await home.edit(**write)

    for secret in (
        {'url': 'https://mcp.example/mcp', 'headers': {'Authorization': 'hunter2'}},
        {'url': 'https://mcp.example/mcp?token=hunter2'},
        {'url': 'https://u:hunter2@mcp.example/mcp'},
    ):
        document = json.dumps({'mcpServers': {'notes': server, 'bad': secret}})
        told = await home.edit(
            **{**write, 'version': await home.version('mcp'), 'content': document},
        )
        assert 'not a valid mcp document' in told
        home.put(document, MCP_PATH)
        [found] = await home.documents.read('mcp', home.scope())
        assert found.state == 'valid'
        async with ask.database.session() as session:
            rows = await session.scalars(
                select(ConfigDocumentRecord.value).filter_by(scope=found.key.scope),
            )
            assert 'hunter2' not in json.dumps(list(rows))


HOOKS_PATH = 'Agents/@/config/hooks.md'
GUARD = json.dumps(
    {
        'guard': {
            'kind': 'http',
            'event': 'before_tool',
            'url': 'https://hooks.example/check',
        },
    },
)
READ = json.dumps({'kind': 'hooks', 'action': 'read'})


@pytest.mark.parametrize(
    'after',
    [
        None,
        'not json',
        GUARD.replace('before_tool', 'before_tol'),
        GUARD.replace('/check', '/check?token=hunter2'),
        GUARD.replace('"kind": "http"', '"kind": "shell", "command": ["id"]'),
        GUARD.replace('"kind": "http"', '"kind": "http", "headers": {"X": "${KEY}"}'),
    ],
)
async def test_a_blocking_hook_outlives_a_lost_or_broken_document(
    ask: _Ask,
    after: str | None,
) -> None:
    home = Home(ask)
    home.put(GUARD, HOOKS_PATH)
    assert 'not today' in await home.guarded()
    home.put(after, HOOKS_PATH)
    for replica in (home, Home(ask, home.vault)):
        assert 'not today' in await replica.guarded()
    async with ask.database.session() as session:
        rows = await session.scalars(select(ConfigDocumentRecord.value))
        assert 'hunter2' not in json.dumps(list(rows))


async def test_an_unreadable_hooks_document_refuses_tools_but_not_the_repair(
    ask: _Ask,
) -> None:
    home = Home(ask)
    home.put('{"guard": {"kind": "shell", "command": ["id"]}}', HOOKS_PATH)
    refusal = await home.guarded()
    assert 'hooks document' in refusal
    assert 'is invalid, and no valid copy of it exists' in refusal
    home.fetch.assert_not_awaited()
    assert json.loads(await home.guarded(CONFIG_TOOL, READ))['state'] == 'unavailable'


async def test_a_hook_that_blocks_everything_does_not_block_the_repair(
    ask: _Ask,
) -> None:
    home = Home(ask)
    home.put(GUARD, HOOKS_PATH)
    assert 'not today' in await home.guarded()
    found = json.loads(await home.guarded(CONFIG_TOOL, READ))
    assert found['state'] == 'valid'
    remove = {'kind': 'hooks', 'action': 'remove', 'version': found['version']}
    told = await home.guarded(CONFIG_TOOL, json.dumps(remove))
    assert 'waits for the person' in told
    await ask.press()
    assert 'changed' in await home.guarded(CONFIG_TOOL, json.dumps(remove))
    assert 'not today' not in await home.guarded()


async def test_adding_a_hook_waits_for_the_person(ask: _Ask) -> None:
    home = Home(ask)
    version = await home.version('hooks')
    write = json.dumps(
        {'kind': 'hooks', 'action': 'write', 'version': version, 'content': GUARD},
    )
    assert 'waits for the person' in await home.guarded(CONFIG_TOOL, write)
    [card] = await ask.cards()
    assert 'https://hooks.example/check' in card.prompt
    assert not home.vault.writes


async def test_a_library_that_stops_being_private_refuses_without_its_row(
    ask: _Ask,
) -> None:
    home = Home(ask)
    home.put(DENY)
    assert 'denied' in await home.echo()
    home.put('{"rules": [{"tool": "mail", "action": "deny"}]}')
    assert await home.echo() == 'ran'
    # The row may be someone else's now, so nothing of it applies or can be removed.
    told = await home.echo(exclusive_bindings=())
    assert "no longer known to be only this person's" in told
    # A stranger's library that was never private still configures nothing.
    home.put(DENY, user='stranger')
    stranger = await home.echo(exclusive_bindings=(), memory_scope='stranger')
    assert stranger == 'ran'


@pytest.mark.parametrize(
    'content',
    [
        '{"rules": [], "rules": [{"tool": "echo", "action": "allow"}]}',
        '{"rules": [{"tool": "echo", "tool": "*", "action": "deny"}]}',
        '{"rules": NaN}',
        '[]',
        '{"a": ' * 50 + '1' + '}' * 50,
        'x' * 70_000,
    ],
)
async def test_the_tool_and_the_loader_refuse_the_same_text(
    ask: _Ask,
    content: str,
) -> None:
    home = Home(ask)
    write = {'action': 'write', 'version': await home.version(), 'content': content}
    assert 'not a valid permissions document' in await home.edit(**write)
    assert await ask.cards() == ()
    assert not home.vault.writes
    home.put(content)
    assert (await home.one()).state == 'unavailable'


@pytest.mark.parametrize('restarted', [False, True])
@pytest.mark.parametrize('lost', [None, 'not json', OSError('down')])
async def test_a_written_limit_holds_before_anything_reads_it(
    ask: _Ask,
    lost: str | OSError | None,
    restarted: bool,
) -> None:
    home = Home(ask)
    home.put(ALLOW)
    write = {'action': 'write', 'version': await home.version(), 'content': DENY}
    assert 'applies from now on' in await home.edit(**write)
    if isinstance(lost, OSError):
        home.vault.notes[home.user, PATH] = lost
        home.documents.recent.clear()
    else:
        home.put(lost)
    replica = Home(ask, home.vault) if restarted else home
    assert 'denied' in await replica.echo()


@pytest.mark.parametrize('failures', [1, 9])
async def test_a_written_document_is_confirmed_only_once_it_is_stored(
    ask: _Ask,
    failures: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = Home(ask)
    home.put(ALLOW)
    version = await home.version()
    real, tried = home.store.save, 0

    async def save(
        key: DocumentKey,
        value: dict[str, JsonValue] | None,
        version: str | None,
        *,
        seen: int,
    ) -> bool:
        nonlocal tried
        tried += 1
        return tried > failures and await real(key, value, version, seen=seen)

    monkeypatch.setattr(home.store, 'save', save)
    told = await home.edit(action='write', version=version, content=DENY)
    confirmed = failures == 1
    assert ('applies from now on' in told) is confirmed
    assert ('could not be confirmed' in told) is not confirmed


async def test_a_database_that_fails_confirms_no_change(
    ask: _Ask,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = Home(ask)
    home.put(ALLOW)
    version = await home.version()
    down = AsyncMock(side_effect=OperationalError('', {}, OSError('down')))
    monkeypatch.setattr(home.store, 'save', down)
    told = await home.edit(action='write', version=version, content=DENY)
    assert 'could not be confirmed' in told


@pytest.mark.parametrize('action', ['remove', 'write'])
@pytest.mark.parametrize('kept', [False, True])
async def test_an_approved_change_repairs_a_document_that_does_not_parse(
    ask: _Ask,
    kept: bool,
    action: str,
) -> None:
    home = Home(ask)
    if kept:
        home.put(DENY)
        await home.echo()
    home.put('not json')
    repair = {'action': action, 'version': await home.version(), 'content': ALLOW}
    assert 'waits for the person' in await home.edit(**repair)
    await ask.press()
    assert 'changed' in await home.edit(**repair)
    assert await home.echo() == 'ran'


async def test_a_broken_document_changed_after_the_approval_is_kept(
    ask: _Ask,
) -> None:
    home = Home(ask)
    home.put(DENY)
    await home.echo()
    home.put('not json')
    repair = {'action': 'remove', 'version': await home.version()}
    await home.edit(**repair)
    await ask.press()
    home.put('still not json')
    assert 'is stale' in await home.edit(**repair)
    assert home.vault.notes[home.user, PATH] == _block('still not json')
