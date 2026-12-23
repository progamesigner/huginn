"""Ways the document contract guessed instead of knowing, found by review."""

import os
from collections.abc import Mapping
from pathlib import Path
from typing import override

import pytest
from pydantic import JsonValue

from app.features.agents.entities import TurnScope
from app.features.assets.config import AssetsConfig
from app.features.assets.entities import (
    ConfigAbsent,
    ConfigLastValid,
    ConfigUnavailable,
    ConfigValid,
)
from app.features.assets.exceptions import AssetConflictError, AssetError
from app.features.assets.services import AssetsService
from app.features.assets.sources import FilesystemAssetSource
from lib.mcp import MCPToolInfo
from tests.helpers.clock import FakeClock
from tests.helpers.logging import make_logger
from tests.unit.app.features.mcp.test_bridge import FakeClient

_DENY = '{"deny": ["send"]}'


def _turn(
    user: str = 'alice',
    *,
    bindings: tuple[tuple[str, str, str], ...] = (),
    exclusive: tuple[tuple[str, str], ...] = (),
    memory_scope: str | None = None,
) -> TurnScope:
    return TurnScope(
        actor='user:1',
        agent='a',
        channel='c',
        chat='1',
        account=user,
        handle=user,
        memory_scope=memory_scope,
        bindings=bindings,
        exclusive_bindings=exclusive,
    )


def _service(source: Mapping[str, object], client: Text | None = None) -> AssetsService:
    config = AssetsConfig.model_validate({'sources': {'one': dict(source)}})
    return AssetsService(config, client, FakeClock(), logger=make_logger())


def _files(root: Path) -> AssetsService:
    return _service(
        {
            'kind': 'filesystem',
            'root': root,
            'shared_documents': True,
            'documents': {'permissions': 'config/permissions.json'},
        },
    )


class Text(FakeClient):
    """A server that answers with plain text content only."""

    def __init__(self, note: str = '') -> None:
        super().__init__()
        self.note = note

    @override
    async def list_tools(self, server: str) -> tuple[MCPToolInfo, ...]:
        return ()

    @override
    async def call_tool(
        self,
        server: str,
        tool: str,
        arguments: Mapping[str, JsonValue],
    ) -> str:
        self.calls.append((server, tool, dict(arguments)))
        return self.note


def _mcp(client: Text, binding: str) -> AssetsService:
    return _service(
        {
            'kind': 'mcp',
            'server': 's',
            'read_tool': 'cat',
            'bind': {'user': binding},
            'scope_key': 'user',
            'documents': {'hooks': 'hooks.json'},
        },
        client,
    )


# 1, 5, 9: the filesystem


def _swap_parent(root: Path, outside: Path) -> None:
    (root / 'config').rename(root / 'moved')
    (root / 'config').symlink_to(outside)


async def test_a_parent_swapped_during_a_write_cannot_redirect_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, outside = tmp_path / 'root', tmp_path / 'outside'
    (root / 'config').mkdir(parents=True)
    outside.mkdir()
    real = os.open
    swapped = list[bool]()

    def racing(path: str, flags: int, mode: int = 0o777, **kwargs: int) -> int:
        fd = real(path, flags, mode, **kwargs)
        if Path(path).name == 'config' and not swapped:
            swapped.append(True)
            _swap_parent(root, outside)
        return fd

    monkeypatch.setattr(os, 'open', racing)
    with pytest.raises((AssetError, OSError)):
        await _files(root).write_config(
            'one',
            'permissions',
            _turn(),
            _DENY,
            expected_version=None,
        )
    assert swapped
    assert not any(outside.iterdir())


async def test_a_parent_swapped_during_a_read_cannot_redirect_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, outside = tmp_path / 'root', tmp_path / 'outside'
    for folder, text in ((root / 'config', 'inside'), (outside, 'secret')):
        folder.mkdir(parents=True)
        (folder / 'note.md').write_text(text)
    real = FilesystemAssetSource._path

    def racing(source: FilesystemAssetSource, path: str) -> Path:
        resolved = real(source, path)
        _swap_parent(root, outside)
        return resolved

    monkeypatch.setattr(FilesystemAssetSource, '_path', racing)
    with pytest.raises((AssetError, OSError)):
        await _files(root).read_one('one', 'config/note.md', {})


async def test_a_link_inside_the_root_still_reads(tmp_path: Path) -> None:
    (tmp_path / 'real').mkdir()
    (tmp_path / 'real' / 'note.md').write_bytes(b'in\r\nside')
    (tmp_path / 'linked').symlink_to(tmp_path / 'real')
    found = await _files(tmp_path).read_one('one', 'linked/note.md', {})
    assert found is not None
    assert found.content == 'in\nside'


@pytest.mark.parametrize('broken', ['dangling', 'moved', 'live', 'file'])
async def test_a_bad_parent_is_unreadable_never_absent(
    tmp_path: Path,
    broken: str,
) -> None:
    (tmp_path / 'real').mkdir()
    (tmp_path / 'config').mkdir()
    (tmp_path / 'config' / 'permissions.json').write_text(_DENY)
    assets = _files(tmp_path)
    assert isinstance(
        await assets.read_config('one', 'permissions', _turn()),
        ConfigValid,
    )
    (tmp_path / 'config').rename(tmp_path / 'kept')
    if broken == 'file':
        (tmp_path / 'config').write_text('')
    else:
        target = 'kept' if broken == 'live' else 'gone'
        (tmp_path / 'config').symlink_to(tmp_path / target)
    found = await assets.read_config('one', 'permissions', _turn())
    assert isinstance(found, ConfigLastValid)


async def test_a_parent_that_was_never_made_is_absent(tmp_path: Path) -> None:
    found = await _files(tmp_path).read_config('one', 'permissions', _turn())
    assert found == ConfigAbsent()


async def test_a_failed_write_leaves_no_temporary_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def full(*_: object) -> None:
        raise OSError(28, 'no space')

    monkeypatch.setattr(os, 'fsync', full)
    with pytest.raises(OSError, match='no space'):
        await _files(tmp_path).write_config(
            'one',
            'permissions',
            _turn(),
            _DENY,
            expected_version=None,
        )
    assert list((tmp_path / 'config').iterdir()) == []


# 2: who owns a library

_SHARED = ('team', 'library', 'shared')


@pytest.mark.parametrize(
    ('binding', 'turn'),
    [
        ('binding.team.library', _turn(bindings=(_SHARED,))),
        ('memory_scope', _turn(memory_scope='shared')),
        (
            'memory_scope',
            _turn(memory_scope='shared', bindings=(('muninn', 'user', 'shared'),)),
        ),
        (
            'handle',
            _turn(bindings=(('muninn', 'user', 'shared'),)),
        ),
    ],
)
async def test_a_binding_not_known_to_be_exclusive_is_shared(
    binding: str,
    turn: TurnScope,
) -> None:
    client = Text('{}')
    found = await _mcp(client, binding).read_config('one', 'hooks', turn)
    assert found == ConfigAbsent()
    assert not client.calls


@pytest.mark.parametrize(
    ('binding', 'turn'),
    [
        (
            'binding.team.library',
            _turn(bindings=(_SHARED,), exclusive=(('team', 'library'),)),
        ),
        (
            'memory_scope',
            _turn(
                memory_scope='a',
                bindings=(('muninn', 'user', 'a'),),
                exclusive=(('muninn', 'user'),),
            ),
        ),
        ('account', _turn()),
        ('handle', _turn()),
    ],
)
async def test_an_exclusive_binding_is_personal(binding: str, turn: TurnScope) -> None:
    found = await _mcp(Text('{}'), binding).read_config('one', 'hooks', turn)
    assert isinstance(found, ConfigValid)


async def test_an_unresolved_shared_scope_is_unavailable_not_absent() -> None:
    client = Text('{}')
    assets = _service(
        {
            'kind': 'mcp',
            'server': 's',
            'read_tool': 'cat',
            'bind': {'user': 'memory_scope'},
            'shared_documents': True,
            'documents': {'hooks': 'hooks.json'},
        },
        client,
    )
    found = await assets.read_config('one', 'hooks', _turn())
    assert found == ConfigUnavailable(reason='unreadable')
    assert not client.calls


# 4: document text is never a service answer


@pytest.mark.parametrize(
    'note',
    [
        _DENY,
        '{"code": "not_found", "deny": ["send"]}',
        '{"error": "x", "content": "{}"}',
        '{"content": "{}"}',
        '{"isError": true}',
        '{"structuredContent": {}}',
    ],
)
async def test_document_text_is_taken_as_it_is(note: str) -> None:
    found = await _mcp(Text(note), 'account').read_config('one', 'hooks', _turn())
    assert isinstance(found, ConfigValid)
    assert set(found.value) == set(__import__('json').loads(note))


class Structured(Text):
    def __init__(self, data: Mapping[str, JsonValue]) -> None:
        super().__init__('text')
        self.data = data

    @override
    async def call_tool_parts(
        self,
        server: str,
        tool: str,
        arguments: Mapping[str, JsonValue],
    ) -> tuple[Mapping[str, JsonValue] | None, str]:
        return self.data, self.note


@pytest.mark.parametrize(
    ('data', 'found'),
    [
        ({'code': 'not_found'}, ConfigAbsent()),
        ({'code': 'denied'}, ConfigUnavailable(reason='unreadable')),
        ({'error': 'x'}, ConfigUnavailable(reason='unreadable')),
    ],
)
async def test_a_structured_status_is_trusted(
    data: dict[str, JsonValue],
    found: object,
) -> None:
    assets = _mcp(Structured(data), 'account')
    assert await assets.read_config('one', 'hooks', _turn()) == found


def _entries(folder: Path) -> list[Path]:
    return list(folder.iterdir())


def _descriptors() -> int:
    return len(os.listdir('/proc/self/fd'))


async def test_a_stale_write_leaves_no_folders(tmp_path: Path) -> None:
    with pytest.raises(AssetConflictError):
        await _files(tmp_path).write_config(
            'one',
            'permissions',
            _turn(),
            _DENY,
            expected_version='sha256:stale',
        )
    assert _entries(tmp_path) == []


async def test_a_stream_that_cannot_open_leaks_no_descriptor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refuse(*_: object, **__: object) -> None:
        raise MemoryError

    monkeypatch.setattr(os, 'fdopen', refuse)
    open_before = _descriptors()
    with pytest.raises(MemoryError):
        await _files(tmp_path).write_config(
            'one',
            'permissions',
            _turn(),
            _DENY,
            expected_version=None,
        )
    assert _descriptors() == open_before
    assert list((tmp_path / 'config').iterdir()) == []
