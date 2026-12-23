import errno
import fcntl
import hashlib
import json
import os
import re
import secrets
import stat
import unicodedata
from abc import ABC, abstractmethod
from collections.abc import Generator, Mapping
from contextlib import contextmanager, suppress
from datetime import date
from pathlib import Path
from typing import cast, override

import yaml
from pydantic import JsonValue, TypeAdapter

from lib.mcp import MCPClientContract, MCPError, MCPToolError
from lib.observability import Logger

from .config import AssetsConfig, FilesystemAssetSourceConfig, MCPAssetSourceConfig
from .entities import Asset, AssetDocument, AssetKind, AssetMeta
from .exceptions import AssetConflictError, AssetError

_NAME = re.compile(r'^[^\s/\\]+$')
_JSON = TypeAdapter(JsonValue)
MAX_FRONTMATTER = 16 * 1024
MAX_DEPTH = 32


def _scalars(value: object) -> object:
    # YAML resolves unquoted timestamps to dates; metadata stays JSON-compatible.
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, dict):
        if any(not isinstance(key, str) for key in value):
            raise ValueError('frontmatter keys must be strings')
        return {key: _scalars(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_scalars(item) for item in value]
    return value


def _load_frontmatter(block: str) -> object:
    # Aliases and deep nesting let a few bytes cost seconds or exhaust the stack.
    depth = 0
    for event in yaml.parse(block):
        if isinstance(event, yaml.CollectionStartEvent):
            depth += 1
        elif isinstance(event, yaml.CollectionEndEvent):
            depth -= 1
        if isinstance(event, yaml.AliasEvent) or depth > MAX_DEPTH:
            raise yaml.YAMLError('aliases and deep nesting are not allowed')
    return yaml.safe_load(block)


def parse(source: str, kind: AssetKind, path: str, content: str) -> Asset:
    lines = content.splitlines(keepends=True)
    front = dict[str, JsonValue]()
    body = content
    if lines and lines[0].strip() == '---':
        end = next((i for i in range(1, len(lines)) if lines[i].strip() == '---'), None)
        if end is None:
            raise ValueError('unterminated frontmatter')
        block = ''.join(lines[1:end])
        if len(block.encode()) > MAX_FRONTMATTER:
            raise ValueError('frontmatter is too large')
        try:
            parsed = _JSON.validate_python(
                _scalars(_load_frontmatter(block) or {}),
            )
        # PyYAML raises KeyError, IndexError and others on malformed tags.
        except Exception as error:
            raise ValueError('invalid frontmatter') from error
        if not isinstance(parsed, dict):
            raise ValueError('frontmatter must be a mapping')
        front = parsed
        body = ''.join(lines[end + 1 :]).lstrip('\r\n')
    name = front.get('name') or _inferred_name(kind, path)
    if kind == 'skill':
        name = str(name)
    if (
        not isinstance(name, str)
        or not name.strip()
        or (kind != 'skill' and (not _NAME.fullmatch(name) or name in {'.', '..'}))
    ):
        raise ValueError('invalid asset name')
    return Asset(
        meta=AssetMeta(
            kind=kind,
            name=name,
            path=path,
            source=source,
            frontmatter=front,
        ),
        body=body,
    )


def _plain_text(value: str) -> str:
    # Control and format characters can hide or reorder what a model reads.
    return ''.join(
        ' ' if char.isspace() else char
        for char in value
        if char.isspace() or unicodedata.category(char) not in {'Cc', 'Cf'}
    )


def bounded(meta: AssetMeta, limits: AssetsConfig) -> AssetMeta:
    """The metadata as it may enter a turn."""
    if len(meta.name) > limits.max_description:
        raise ValueError('asset name is too long')
    description = meta.frontmatter.get('description')
    if description is None:
        return meta
    text = _plain_text(str(description))[: limits.max_description]
    return meta.model_copy(
        update={'frontmatter': {**meta.frontmatter, 'description': text}},
    )


# NOTE: kinds whose file is named after them; the others sit in a folder that is
_FLAT = frozenset[AssetKind]({'command', 'workflow'})


def _inferred_name(kind: AssetKind, path: str) -> str:
    return Path(path).stem if kind in _FLAT else Path(path).parent.name


def _payload(raw: str) -> object:
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return raw
    # Accept both a direct service result and MCP text/structured envelopes.
    if isinstance(data, dict) and isinstance(data.get('structuredContent'), dict):
        data = data['structuredContent']
    if isinstance(data, dict) and data.get('isError'):
        raise AssetError('asset service reported an error')
    if isinstance(data, dict) and isinstance(data.get('content'), list):
        blocks = data['content']
        text = '\n'.join(
            item['text']
            for item in blocks
            if isinstance(item, dict) and isinstance(item.get('text'), str)
        )
        return _payload(text)
    return data


class AssetSource(ABC):
    """One library. Implementations say how to list, read and write its files."""

    def __init__(self, name: str, *, logger: Logger) -> None:
        self.name = name
        self.logger = logger.bind(component='assets', source=name)

    def _required(self, value: str | None, field: str) -> str:
        if value is None:
            raise AssetError(f'asset source {self.name!r} has no {field}')
        return value

    @abstractmethod
    async def read(
        self,
        path: str,
        scope: Mapping[str, JsonValue],
    ) -> AssetDocument | None: ...

    @abstractmethod
    async def read_document(
        self,
        path: str,
        scope: Mapping[str, JsonValue],
        *,
        max_bytes: int,
    ) -> AssetDocument | None:
        """Like `read`, but only a file known not to exist is None."""

    @abstractmethod
    async def write(
        self,
        path: str,
        scope: Mapping[str, JsonValue],
        content: str,
        *,
        expected_version: str | None,
    ) -> None:
        """Replace the file at `expected_version`, or create it when that is None."""

    @abstractmethod
    async def paths(
        self,
        kind: AssetKind,
        scope: Mapping[str, JsonValue],
    ) -> tuple[str, ...]: ...

    async def inventory(
        self,
        kind: AssetKind,
        scope: Mapping[str, JsonValue],
        limits: AssetsConfig,
    ) -> tuple[AssetMeta, ...]:
        metas = dict[str, AssetMeta]()
        duplicates = set[str]()
        # Sorted, so a duplicate skill always resolves to the same path.
        paths = sorted(await self.paths(kind, scope))
        if (skipped := len(paths) - limits.max_files) > 0:
            self.logger.warning(
                'Skipping %d %s files beyond the first %d',
                skipped,
                kind,
                limits.max_files,
            )
        for path in paths[: limits.max_files]:
            try:
                document = await self.read(path, scope)
            except UnicodeDecodeError, PermissionError:
                self.logger.warning('Skipping unreadable %s at %s', kind, path)
                continue
            if document is None:
                continue
            if len(document.content.encode()) > limits.max_file_bytes:
                self.logger.warning('Skipping oversized %s at %s', kind, path)
                continue
            try:
                meta = bounded(
                    parse(self.name, kind, path, document.content).meta,
                    limits,
                )
            except ValueError:
                self.logger.warning('Skipping invalid %s metadata at %s', kind, path)
                continue
            # Otherwise one file could take another's name and replace it.
            if meta.name != _inferred_name(kind, path):
                self.logger.warning(
                    'Skipping %s at %s: its name differs from its path',
                    kind,
                    path,
                )
                continue
            if meta.name in metas and kind == 'skill':
                self.logger.warning(
                    'Skipping duplicate skill %r at %s; keeping %s',
                    meta.name,
                    path,
                    metas[meta.name].path,
                )
                continue
            if meta.name in metas:
                # A duplicated command or subagent is withheld rather than
                # guessed; the rest of the inventory stays usable.
                self.logger.warning(
                    'Withholding duplicate %s %r at %s and %s',
                    kind,
                    meta.name,
                    metas[meta.name].path,
                    path,
                )
                duplicates.add(meta.name)
                continue
            metas[meta.name] = meta
        return self._within_budget(
            kind,
            [meta for name, meta in metas.items() if name not in duplicates],
            limits,
        )

    def _within_budget(
        self,
        kind: AssetKind,
        metas: list[AssetMeta],
        limits: AssetsConfig,
    ) -> tuple[AssetMeta, ...]:
        kept = list[AssetMeta]()
        used = 0
        for meta in metas:
            used += len(str(meta.frontmatter.get('description') or meta.name))
            if used > limits.max_descriptions:
                self.logger.warning(
                    'Skipping %d %s entries: descriptions exceed %d characters',
                    len(metas) - len(kept),
                    kind,
                    limits.max_descriptions,
                )
                break
            kept.append(meta)
        return tuple(kept)


def digest(content: bytes) -> str:
    return f'sha256:{hashlib.sha256(content).hexdigest()}'


class MCPAssetSource(AssetSource):
    def __init__(
        self,
        name: str,
        config: MCPAssetSourceConfig,
        client: MCPClientContract | None,
        *,
        logger: Logger,
    ) -> None:
        super().__init__(name, logger=logger)
        self.config = config
        self.client = client

    def _client(self) -> MCPClientContract:
        if self.client is None:
            raise AssetError('MCP asset source has no client')
        return self.client

    @override
    async def read(
        self,
        path: str,
        scope: Mapping[str, JsonValue],
    ) -> AssetDocument | None:
        return await self._read(path, scope, versioned=path == self.config.brief_path)

    @override
    async def read_document(
        self,
        path: str,
        scope: Mapping[str, JsonValue],
        *,
        max_bytes: int,
    ) -> AssetDocument | None:
        read_tool = self._required(self.config.read_tool, 'read_tool')
        arguments = await self._arguments(read_tool, path, scope, versioned=True)
        try:
            data, text = await self._client().call_tool_parts(
                self.config.server,
                read_tool,
                arguments,
            )
        except MCPToolError as error:
            if error.code == 'not_found':
                return None
            raise
        if data is not None:
            if data.get('code') == 'not_found':
                return None
            if data.get('code') or data.get('error'):
                raise AssetError('asset read failed')
            if isinstance(content := data.get('content'), str):
                version = data.get('version')
                return AssetDocument(
                    content=content,
                    version=version if isinstance(version, str) else None,
                )
        return AssetDocument(content=text)

    async def _arguments(
        self,
        read_tool: str,
        path: str,
        scope: Mapping[str, JsonValue],
        *,
        versioned: bool,
    ) -> dict[str, JsonValue]:
        arguments = {**scope, 'path': path}
        if versioned:
            # Older memory services can still supply read-only content. Request
            # versions only when the read schema advertises the opt-in field.
            try:
                infos = await self._client().list_tools(self.config.server)
            except MCPError:
                infos = ()
            for info in infos:
                if info.name != read_tool or not isinstance(
                    info.input_schema,
                    dict,
                ):
                    continue
                properties = info.input_schema.get('properties')
                if isinstance(properties, dict) and 'include_version' in properties:
                    arguments['include_version'] = True
        return arguments

    async def _read(
        self,
        path: str,
        scope: Mapping[str, JsonValue],
        *,
        versioned: bool,
    ) -> AssetDocument | None:
        read_tool = self._required(self.config.read_tool, 'read_tool')
        arguments = await self._arguments(read_tool, path, scope, versioned=versioned)
        read = (
            self._client().call_tool_result
            if arguments.get('include_version')
            else self._client().call_tool
        )
        try:
            raw = _payload(
                await read(
                    self.config.server,
                    read_tool,
                    arguments,
                ),
            )
        except MCPToolError as error:
            if error.code == 'not_found':
                return None
            raise
        if isinstance(raw, dict):
            if raw.get('code') == 'not_found':
                return None
            if raw.get('code') or raw.get('error'):
                raise AssetError('asset read failed')
            content = raw.get('content')
            if not isinstance(content, str):
                raise AssetError('asset read returned no content')
            version = raw.get('version')
            return AssetDocument(
                content=content,
                version=version if isinstance(version, str) else None,
            )
        if isinstance(raw, str):
            return AssetDocument(content=raw)
        raise AssetError('invalid asset read response')

    @override
    async def write(
        self,
        path: str,
        scope: Mapping[str, JsonValue],
        content: str,
        *,
        expected_version: str | None,
    ) -> None:
        names = self.config.write_arguments
        if self.config.write_tool is None or names is None:
            raise AssetError(f'asset source {self.name!r} is read-only')
        expectation = (
            {names.expected_absent: True}
            if expected_version is None
            else {names.expected_version: expected_version}
        )
        try:
            raw = _payload(
                await self._client().call_tool_result(
                    self.config.server,
                    self.config.write_tool,
                    {names.path: path, names.content: content, **expectation, **scope},
                ),
            )
        except MCPToolError as error:
            if error.code == 'conflict':
                raise AssetConflictError('the document changed') from error
            raise
        if isinstance(raw, dict):
            if raw.get('code') == 'conflict' or raw.get('conflict') is True:
                raise AssetConflictError('the document changed')
            if raw.get('code') or raw.get('error'):
                raise AssetError('asset write failed')

    @override
    async def paths(
        self,
        kind: AssetKind,
        scope: Mapping[str, JsonValue],
    ) -> tuple[str, ...]:
        list_tool = self._required(self.config.list_tool, 'list_tool')
        glob = self._required(self.config.globs.for_kind(kind), f'globs.{kind}')
        list_tool = self._required(self.config.list_tool, 'list_tool')
        paths = list[str]()
        cursor = None
        seen = set()
        while True:
            args = {**scope, 'glob': glob}
            if cursor is not None:
                args['cursor'] = cursor
            data = _payload(
                await self._client().call_tool(
                    self.config.server,
                    list_tool,
                    args,
                ),
            )
            items = data.get('items') if isinstance(data, dict) else data
            if not isinstance(items, list) or any(
                not isinstance(path, str) for path in items
            ):
                raise AssetError('invalid asset inventory response')
            paths.extend(cast(list[str], items))
            cursor = data.get('next_cursor') if isinstance(data, dict) else None
            if cursor is None:
                return tuple(dict.fromkeys(paths))
            if not isinstance(cursor, str) or cursor in seen:
                raise AssetError('invalid asset inventory cursor')
            seen.add(cursor)


class FilesystemAssetSource(AssetSource):
    def __init__(
        self,
        name: str,
        config: FilesystemAssetSourceConfig,
        *,
        logger: Logger,
    ) -> None:
        super().__init__(name, logger=logger)
        self.config = config

    def _path(self, path: str) -> Path:
        root = self.config.root.resolve(strict=True)
        candidate = (root / path).resolve(strict=True)
        if not candidate.is_relative_to(root):
            raise ValueError('asset path escapes its root')
        return candidate

    @override
    async def read(
        self,
        path: str,
        scope: Mapping[str, JsonValue],
    ) -> AssetDocument | None:
        try:
            # Links inside the root are followed here, and nothing after that.
            resolved = self._path(path).relative_to(self.config.root.resolve())
        except FileNotFoundError:
            return None
        with self._parent(resolved.as_posix()) as found:
            data = None if found is None else self._contents(*found)
        if data is None:
            return None
        # Line endings as text mode gives them.
        text = data.decode().replace('\r\n', '\n').replace('\r', '\n')
        return AssetDocument(content=text)

    @override
    async def read_document(
        self,
        path: str,
        scope: Mapping[str, JsonValue],
        *,
        max_bytes: int,
    ) -> AssetDocument | None:
        return self._read_document(path, max_bytes)

    @contextmanager
    def _parent(
        self,
        path: str,
        *,
        create: bool = False,
    ) -> Generator[tuple[int, str] | None]:
        """The open folder of `path` and its name; None if a folder does not exist."""
        *folders, name = Path(path).parts
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        folder = os.open(self.config.root.resolve(strict=True), flags)
        try:
            for part in folders:
                if create:
                    with suppress(FileExistsError):
                        os.mkdir(part, dir_fd=folder)
                try:
                    child = os.open(part, flags, dir_fd=folder)
                except FileNotFoundError:
                    yield None
                    return
                os.close(folder)
                folder = child
            yield folder, name
        finally:
            os.close(folder)

    def _contents(self, folder: int, name: str, limit: int = -1) -> bytes | None:
        # O_NONBLOCK keeps a FIFO from blocking the event loop.
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        try:
            file = os.open(name, flags, dir_fd=folder)
        except FileNotFoundError:
            return None
        try:
            if not stat.S_ISREG(os.fstat(file).st_mode):
                raise AssetError('asset document is not a regular file')
            with os.fdopen(file, 'rb', closefd=False) as stream:
                return stream.read(limit)
        finally:
            os.close(file)

    def _read_document(self, path: str, max_bytes: int) -> AssetDocument | None:
        with self._parent(path) as found:
            data = None if found is None else self._contents(*found, max_bytes + 1)
        if data is None:
            return None
        if len(data) > max_bytes:
            raise AssetError('asset document is too large')
        return AssetDocument(content=data.decode(), version=digest(data))

    @override
    async def write(
        self,
        path: str,
        scope: Mapping[str, JsonValue],
        content: str,
        *,
        expected_version: str | None,
    ) -> None:
        try:
            self._replace(path, content.encode(), expected_version)
        except OSError as error:
            if error.errno in {errno.ELOOP, errno.ENOTDIR}:
                raise AssetError(
                    'asset path passes through a link or a file',
                ) from error
            raise

    def _replace(self, path: str, data: bytes, expected_version: str | None) -> None:
        # Only a first write makes folders, so a refused update leaves none behind.
        with self._parent(path, create=expected_version is None) as found:
            if found is None:
                raise AssetConflictError('the document changed')
            folder, name = found
            # Serializes writers that use this contract; the lock ends with the close.
            fcntl.flock(folder, fcntl.LOCK_EX)
            current = self._contents(folder, name)
            if (None if current is None else digest(current)) != expected_version:
                raise AssetConflictError('the document changed')
            temporary = f'.{name}.{secrets.token_hex(8)}'
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            file = os.open(temporary, flags, 0o600, dir_fd=folder)
            try:
                with os.fdopen(file, 'wb', closefd=False) as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(file)
                os.replace(temporary, name, src_dir_fd=folder, dst_dir_fd=folder)
            finally:
                os.close(file)
                with suppress(FileNotFoundError):
                    os.unlink(temporary, dir_fd=folder)

    @override
    async def paths(
        self,
        kind: AssetKind,
        scope: Mapping[str, JsonValue],
    ) -> tuple[str, ...]:
        root = self.config.root.resolve(strict=True)
        glob = self._required(self.config.globs.for_kind(kind), f'globs.{kind}')
        found = list[str]()
        for path in sorted(root.glob(glob)):
            try:
                if path.is_file():
                    found.append(self._path(str(path)).relative_to(root).as_posix())
                elif path.is_symlink():
                    self.logger.warning('Skipping broken %s link at %s', kind, path)
            except OSError, ValueError:
                self.logger.warning('Skipping unusable %s path %s', kind, path)
        return tuple(found)
