"""Named configuration documents read through an asset source."""

import hashlib
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any, get_args, override

import pytest
from pydantic import JsonValue

from app.features.agents.entities import TurnScope
from app.features.assets.config import AssetsConfig
from app.features.assets.entities import (
    ConfigAbsent,
    ConfigLastValid,
    ConfigName,
    ConfigUnavailable,
    ConfigValid,
)
from app.features.assets.exceptions import AssetConflictError, AssetError
from app.features.assets.services import AssetsService
from lib.mcp import MCPToolError, MCPToolInfo
from tests.helpers.clock import FakeClock
from tests.helpers.logging import make_logger
from tests.unit.app.features.mcp.test_bridge import FakeClient

_NAMES = get_args(ConfigName.__value__)


def _turn(
    user: str | None = 'u',
    *,
    exclusive: bool = True,
) -> TurnScope:
    return TurnScope(
        actor='user:1',
        agent='a',
        channel='c',
        chat='1',
        account=user,
        handle=user,
        display_name=user,
        memory_scope=user,
        bindings=(('muninn', 'user', user),) if user else (),
        exclusive_bindings=(('muninn', 'user'),) if user and exclusive else (),
    )


def _files_in(folder: Path) -> list[str]:
    return sorted(path.name for path in folder.iterdir())


def _block(text: str) -> str:
    return f'# Notes\n\n```json\n{text}\n```\n'


class Vault(FakeClient):
    """One note per (user, path); a stored exception is raised on read."""

    def __init__(self) -> None:
        super().__init__()
        self.notes = dict[tuple[str, str], str | Exception]()
        self.writes = list[dict[str, JsonValue]]()

    @override
    async def list_tools(self, server: str) -> tuple[MCPToolInfo, ...]:
        return ()

    def _put(self, arguments: Mapping[str, JsonValue]) -> str:
        self.writes.append(dict(arguments))
        key = str(arguments.get('user')), str(arguments['file'])
        current = self.notes.get(key)
        stale = (
            current is not None
            if arguments.get('must_be_new')
            else not isinstance(current, str) or _hash(current) != arguments['rev']
        )
        if stale:
            return json.dumps({'code': 'conflict'})
        self.notes[key] = str(arguments['body'])
        return '{}'

    @override
    async def call_tool(
        self,
        server: str,
        tool: str,
        arguments: Mapping[str, JsonValue],
    ) -> str:
        self.calls.append((server, tool, dict(arguments)))
        if tool == 'put':
            return self._put(arguments)
        note = self.notes.get((str(arguments.get('user')), str(arguments['path'])))
        if isinstance(note, Exception):
            raise note
        if note is None:
            raise MCPToolError('not_found')
        return note

    @override
    async def call_tool_parts(
        self,
        server: str,
        tool: str,
        arguments: Mapping[str, JsonValue],
    ) -> tuple[Mapping[str, JsonValue] | None, str]:
        note = await self.call_tool(server, tool, arguments)
        return {'content': note, 'version': _hash(note)}, note


def _hash(content: str) -> str:
    return hashlib.sha256(content.encode()).hexdigest()


def _muninn_source(**options: JsonValue) -> dict[str, JsonValue]:
    return {
        'kind': 'mcp',
        'server': 'memory',
        'read_tool': 'cat',
        'bind': {'user': 'memory_scope'},
        'scope_key': 'user',
        'documents': {name: _path(name) for name in _NAMES},
        **options,
    }


_WRITES = dict[str, JsonValue](
    {
        'write_tool': 'put',
        'write_arguments': {
            'path': 'file',
            'content': 'body',
            'expected_version': 'rev',
            'expected_absent': 'must_be_new',
        },
    },
)


def _service(
    source: Mapping[str, Any],
    client: Vault | None = None,
    *,
    max_entries: int = 256,
) -> AssetsService:
    config = AssetsConfig.model_validate(
        {'sources': {'one': dict(source)}, 'max_entries': max_entries},
    )
    return AssetsService(config, client, FakeClock(), logger=make_logger())


def _muninn(client: Vault, *, max_entries: int = 256) -> AssetsService:
    return _service(_muninn_source(), client, max_entries=max_entries)


def _files(root: Path, **options: JsonValue) -> AssetsService:
    return _service(
        {'kind': 'filesystem', 'root': root, 'shared_documents': True, **options},
    )


def _path(name: str) -> str:
    return f'Agents/@/config/{name}.md'


@pytest.mark.parametrize('name', _NAMES)
async def test_default_locations(tmp_path: Path, name: ConfigName) -> None:
    (tmp_path / f'{name}.json').write_text('{"a": 1}')
    files = _files(tmp_path)
    client = Vault()
    client.notes['u', _path(name)] = _block('{"a": 1}')
    for assets in (files, _muninn(client)):
        found = await assets.read_config('one', name, _turn())
        assert isinstance(found, ConfigValid)
        assert found.value == {'a': 1}
        assert found.version


async def test_generic_mcp_has_no_location_until_configured() -> None:
    client = Vault()
    client.notes['u', 'cfg/h.json'] = '{"b": 2}'
    bare = _service(_muninn_source(documents={}), client)
    assert await bare.read_config('one', 'hooks', _turn()) == ConfigAbsent()
    assert not client.calls
    named = _service(_muninn_source(documents={'hooks': 'cfg/h.json'}), client)
    found = await named.read_config('one', 'hooks', _turn())
    assert isinstance(found, ConfigValid)
    assert found.value == {'b': 2}


@pytest.mark.parametrize(
    'scoping',
    [
        {'bind': {'label': 'account.display_name'}, 'inject': {'user': 'default'}},
        {'bind': {'user': 'account.display_name'}},
        {'bind': {'user': 'agent'}},
        {'bind': {'label': 'memory_scope'}},
        {'scope_key': None},
    ],
)
async def test_a_shared_scope_supplies_no_config(
    scoping: dict[str, JsonValue],
) -> None:
    client = Vault()
    for owner in ('default', 'a', 'None'):
        client.notes[owner, _path('hooks')] = _block('{}')
    shared = _service(_muninn_source(**scoping), client)
    scope = _turn('default')
    assert await shared.read_config('one', 'hooks', scope) == ConfigAbsent()
    assert not client.calls
    opted = _service(_muninn_source(**scoping, shared_documents=True), client)
    assert isinstance(await opted.read_config('one', 'hooks', scope), ConfigValid)


@pytest.mark.parametrize(
    'source',
    ['account', 'account.handle', 'handle', 'memory_scope'],
)
async def test_a_personal_scope_key_is_enough(source: str) -> None:
    client = Vault()
    client.notes['a', _path('hooks')] = _block('{}')
    assets = _service(_muninn_source(bind={'user': source}), client)
    assert isinstance(
        await assets.read_config('one', 'hooks', _turn('a')),
        ConfigValid,
    )


async def test_a_filesystem_source_is_shared_until_it_opts_in(tmp_path: Path) -> None:
    (tmp_path / 'hooks.json').write_text('{}')
    closed = _service({'kind': 'filesystem', 'root': tmp_path})
    assert await closed.read_config('one', 'hooks', _turn()) == ConfigAbsent()


async def test_the_name_set_is_closed(tmp_path: Path) -> None:
    assets = _files(tmp_path)
    with pytest.raises(ValueError, match='unknown configuration document'):
        await assets.read_config('one', json.loads('"workflows"'), _turn())


@pytest.mark.parametrize(
    'content',
    [
        '{}',
        '```\n{}\n```',
        _block('{}') + _block('{}'),
        '```json\n{}',
        _block('[1]'),
        _block('"text"'),
        _block('{"a": 1, "a": 2}'),
        _block('{"o": {"a": 1, "a": 2}}'),
        _block('{"a": NaN}'),
        _block('{"a":'),
        '````md\n```json\n{}\n```\n````',
        _block('{"a": "' + 'x' * 70000 + '"}'),
        _block('[' * 20000 + ']' * 20000),
    ],
)
async def test_bad_documents_are_invalid(content: str) -> None:
    client = Vault()
    client.notes['u', _path('permissions')] = content
    found = await _muninn(client).read_config('one', 'permissions', _turn())
    assert found == ConfigUnavailable(reason='invalid', current=_hash(content))


async def test_variables_stay_literal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv('SECRET_TOKEN', 'leaked')
    client = Vault()
    client.notes['u', _path('mcp')] = _block('{"auth": "${SECRET_TOKEN}"}')
    found = await _muninn(client).read_config('one', 'mcp', _turn())
    assert isinstance(found, ConfigValid)
    assert found.value == {'auth': '${SECRET_TOKEN}'}


@pytest.mark.parametrize(
    'broken',
    [
        _block('{"SECRET": '),
        RuntimeError('denied SECRET'),
        ConnectionError('SECRET'),
    ],
)
async def test_the_last_valid_document_survives_and_stays_in_its_scope(
    broken: str | Exception,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    client = Vault()
    client.notes['alice', _path('permissions')] = _block('{"who": "alice"}')
    assets = _muninn(client)
    alice, bob = _turn('alice'), _turn('bob')
    first = await assets.read_config('one', 'permissions', alice)
    assert isinstance(first, ConfigValid)
    first.value['who'] = 'mutated by a consumer'
    for user in ('alice', 'bob'):
        client.notes[user, _path('permissions')] = broken
    kept = await assets.read_config('one', 'permissions', alice)
    assert isinstance(kept, ConfigLastValid)
    assert kept.value == {'who': 'alice'}
    assert isinstance(
        await assets.read_config('one', 'permissions', bob),
        ConfigUnavailable,
    )
    assert isinstance(await assets.read_config('one', 'hooks', alice), ConfigAbsent)
    logged = ''.join(capsys.readouterr()) + caplog.text
    assert 'permissions' in logged
    assert 'SECRET' not in logged


async def test_a_deleted_document_is_absent_and_forgotten() -> None:
    client = Vault()
    client.notes['u', _path('hooks')] = _block('{}')
    assets = _muninn(client)
    scope = _turn()
    await assets.read_config('one', 'hooks', scope)
    del client.notes['u', _path('hooks')]
    assert await assets.read_config('one', 'hooks', scope) == ConfigAbsent()
    client.notes['u', _path('hooks')] = '{'
    found = await assets.read_config('one', 'hooks', scope)
    assert isinstance(found, ConfigUnavailable)


async def test_the_fallback_cache_is_bounded() -> None:
    client = Vault()
    assets = _muninn(client, max_entries=2)
    for user in ('a', 'b', 'c'):
        client.notes[user, _path('hooks')] = _block('{}')
        await assets.read_config('one', 'hooks', _turn(user))
    assert len(assets.documents) == 2
    for user in ('a', 'c'):
        client.notes[user, _path('hooks')] = '{'
    assert isinstance(
        await assets.read_config('one', 'hooks', _turn('a')),
        ConfigUnavailable,
    )
    assert isinstance(
        await assets.read_config('one', 'hooks', _turn('c')),
        ConfigLastValid,
    )


async def test_every_read_is_fresh() -> None:
    client = Vault()
    assets = _muninn(client)
    for number in (1, 2):
        client.notes['u', _path('permissions')] = _block(f'{{"v": {number}}}')
        found = await assets.read_config('one', 'permissions', _turn())
        assert isinstance(found, ConfigValid)
        assert found.value == {'v': number}


@pytest.mark.parametrize('kind', ['mcp', 'filesystem'])
async def test_writes_compare_and_set(tmp_path: Path, kind: str) -> None:
    client = Vault()
    if kind == 'mcp':
        assets = _service(_muninn_source(**_WRITES), client)
        first, second = _block('{"v": 1}'), _block('{"v": 2}')
    else:
        assets = _files(tmp_path)
        first, second = '{"v": 1}', '{"v": 2}'
    scope = _turn()

    async def write(content: str, version: str | None) -> ConfigValid:
        return await assets.write_config(
            'one',
            'hooks',
            scope,
            content,
            expected_version=version,
        )

    created = await write(first, None)
    assert created.value == {'v': 1}
    with pytest.raises(AssetConflictError):
        await write(second, None)
    with pytest.raises(AssetConflictError):
        await write(second, 'stale')
    assert await assets.read_config('one', 'hooks', scope) == created
    updated = await write(second, created.version)
    assert updated.value == {'v': 2}
    assert await assets.read_config('one', 'hooks', scope) == updated
    with pytest.raises(ValueError, match=r'JSON|fenced'):
        await write('[]', updated.version)
    assert await assets.read_config('one', 'hooks', scope) == updated
    if kind == 'mcp':
        assert all(call['user'] == 'u' for call in client.writes)
    else:
        assert _files_in(tmp_path) == ['hooks.json']


async def test_a_source_without_a_write_tool_is_read_only() -> None:
    client = Vault()
    with pytest.raises(AssetError, match='read-only'):
        await _muninn(client).write_config(
            'one',
            'hooks',
            _turn(),
            _block('{}'),
            expected_version=None,
        )
    assert not client.calls


def test_write_arguments_cannot_replace_the_scope() -> None:
    arguments = dict[str, JsonValue](
        {
            'path': 'user',
            'content': 'body',
            'expected_version': 'rev',
            'expected_absent': 'new',
        },
    )
    with pytest.raises(ValueError, match='overlap'):
        _service(_muninn_source(write_tool='put', write_arguments=arguments))


async def test_a_file_outside_the_root_is_never_written(tmp_path: Path) -> None:
    root = tmp_path / 'root'
    root.mkdir()
    (tmp_path / 'out.json').write_text('{}')
    (root / 'hooks.json').symlink_to(tmp_path / 'out.json')
    with pytest.raises(AssetError):
        await _files(root).write_config(
            'one',
            'hooks',
            _turn(),
            '{"a": 1}',
            expected_version=None,
        )
    assert (tmp_path / 'out.json').read_text() == '{}'


@pytest.mark.parametrize('case', ['outside', 'dangling', 'directory', 'no_root'])
async def test_unreadable_files_are_not_absent(tmp_path: Path, case: str) -> None:
    root = tmp_path / 'root'
    root.mkdir()
    target = root / 'hooks.json'
    assets = _files(root)
    if case == 'outside':
        (tmp_path / 'secret.json').write_text('{}')
        target.symlink_to(tmp_path / 'secret.json')
    elif case == 'dangling':
        target.symlink_to(root / 'gone.json')
    elif case == 'directory':
        target.mkdir()
    else:
        root.rmdir()
    found = await assets.read_config('one', 'hooks', _turn())
    assert isinstance(found, ConfigUnavailable)


@pytest.mark.parametrize('location', ['/etc/x.json', '../x.json'])
def test_locations_stay_inside_their_root(tmp_path: Path, location: str) -> None:
    with pytest.raises(ValueError, match='within its root'):
        _service(
            {
                'kind': 'filesystem',
                'root': tmp_path,
                'documents': {'hooks': location},
            },
        )
