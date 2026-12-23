import asyncio
import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal, get_args, override

from pydantic import JsonValue

from app.features.agents.entities import TurnScope
from lib.mcp import MCPClientContract, MCPError
from lib.observability import Logger
from lib.temporal import ClockContract

from .config import AssetsConfig, MCPAssetSourceConfig
from .contracts import AssetsServiceContract
from .documents import parse_document
from .entities import (
    Asset,
    AssetDocument,
    AssetKind,
    AssetMeta,
    ConfigAbsent,
    ConfigDocument,
    ConfigLastValid,
    ConfigName,
    ConfigUnavailable,
    ConfigValid,
)
from .exceptions import AssetError
from .sources import FilesystemAssetSource, MCPAssetSource, bounded, digest, parse

type CacheKey = tuple[str, AssetKind, str]
type DocumentKey = tuple[str, ConfigName, str]


def _version(document: AssetDocument) -> str:
    return document.version or digest(document.content.encode())


def _scope_key(scope: Mapping[str, JsonValue]) -> str:
    return json.dumps(dict(scope), sort_keys=True, separators=(',', ':'))


@dataclass(frozen=True)
class Inventory:
    expires: datetime
    items: tuple[AssetMeta, ...]


@dataclass
class Refresh:
    task: asyncio.Task[tuple[AssetMeta, ...]]
    waiters: int = 0


class AssetsService(AssetsServiceContract):
    cache: dict[CacheKey, Inventory]
    pending: dict[CacheKey, Refresh]

    def __init__(
        self,
        config: AssetsConfig,
        client: MCPClientContract | None,
        clock: ClockContract,
        *,
        logger: Logger,
        ttl: timedelta = timedelta(minutes=15),
    ) -> None:
        self.config = config
        self.clock = clock
        self.ttl = ttl
        self.sources = {
            name: MCPAssetSource(name, source, client, logger=logger)
            if isinstance(source, MCPAssetSourceConfig)
            else FilesystemAssetSource(name, source, logger=logger)
            for name, source in config.sources.items()
        }
        self.logger = logger.bind(component='assets')
        # Last valid documents, oldest first; None records a deletion.
        self.documents = dict[DocumentKey, tuple[int, ConfigValid | None]]()
        self.reads = 0
        self.ignored = set[tuple[str, ConfigName]]()
        self.cache = {}
        self.pending = {}
        self.generation = 0

    @override
    def invalidate(self, source: str | None = None) -> None:
        self.generation += 1
        self.cache = {
            key: value
            for key, value in self.cache.items()
            if source is not None and key[0] != source
        }
        # Old in-flight callers may finish, but subsequent callers must refresh.
        self.pending = {
            key: value
            for key, value in self.pending.items()
            if source is not None and key[0] != source
        }

    async def _refresh(
        self,
        key: CacheKey,
        scope: Mapping[str, JsonValue],
        generation: int,
    ) -> tuple[AssetMeta, ...]:
        items = await self.sources[key[0]].inventory(key[1], scope, self.config)
        if generation == self.generation and len(self.cache) < self.config.max_entries:
            self.cache[key] = Inventory(self.clock.now() + self.ttl, items)
        return items

    @override
    async def inventory(
        self,
        source: str,
        kind: AssetKind,
        scope: Mapping[str, JsonValue],
    ) -> tuple[AssetMeta, ...]:
        self.config.resolve_source(source)
        now = self.clock.now()
        self.cache = {
            key: value for key, value in self.cache.items() if value.expires > now
        }
        key = source, kind, _scope_key(scope)
        if cached := self.cache.get(key):
            return cached.items
        refresh = self.pending.get(key)
        if refresh is None:
            # At capacity reads bypass caching; the in-flight table is bounded too.
            if len(self.pending) >= self.config.max_entries:
                return await self.sources[source].inventory(kind, scope, self.config)
            task = asyncio.create_task(self._refresh(key, dict(scope), self.generation))
            refresh = Refresh(task)
            self.pending[key] = refresh
        refresh.waiters += 1
        try:
            return await asyncio.shield(refresh.task)
        finally:
            refresh.waiters -= 1
            if not refresh.waiters:
                if self.pending.get(key) is refresh:
                    del self.pending[key]
                if not refresh.task.done():
                    refresh.task.cancel()
                await asyncio.gather(refresh.task, return_exceptions=True)

    def _document_path(self, source: str, name: ConfigName) -> str | None:
        config = self.config.resolve_source(source)
        if name not in get_args(ConfigName.__value__):
            raise ValueError(f'unknown configuration document {name!r}')
        return config.documents.for_name(name)

    def _remember(
        self,
        key: DocumentKey,
        read: int,
        found: ConfigValid | None,
    ) -> None:
        # A slow older read must not replace what a newer one saw.
        if key in self.documents and self.documents[key][0] > read:
            return
        self.documents.pop(key, None)
        self.documents[key] = read, found
        while len(self.documents) > self.config.max_entries:
            del self.documents[next(iter(self.documents))]

    def _fallback(
        self,
        key: DocumentKey,
        reason: Literal['invalid', 'unreadable'],
        error: Exception,
        current: str | None = None,
    ) -> ConfigDocument:
        # Error text can quote the document, so only its type is logged.
        self.logger.warning(
            'Configuration document %s of source=%s is %s (%s)',
            key[1],
            key[0],
            reason,
            type(error).__name__,
        )
        if (kept := self.documents.get(key, (0, None))[1]) is None:
            return ConfigUnavailable(reason=reason, current=current)
        return ConfigLastValid(
            **kept.model_copy(deep=True).model_dump(),
            reason=reason,
            current=current,
        )

    @override
    async def read_config(
        self,
        source: str,
        name: ConfigName,
        turn: TurnScope,
    ) -> ConfigDocument:
        path = self._document_path(source, name)
        if path is None:
            return ConfigAbsent()
        if not self.config.sources[source].reads_documents(turn):
            if (source, name) not in self.ignored:
                self.ignored.add((source, name))
                self.logger.warning(
                    'Ignoring %s of source=%s: its scope is not private to a person',
                    name,
                    source,
                )
            return ConfigAbsent()
        scope = self.config.binding(source, turn)
        if scope is None:
            # Without knowing whose library it is, nobody knows what it holds.
            return ConfigUnavailable(reason='unreadable')
        key = source, name, _scope_key(scope)
        self.reads += 1
        read = self.reads
        try:
            document = await self.sources[source].read_document(
                path,
                scope,
                max_bytes=self.config.max_file_bytes,
            )
        except (MCPError, OSError, ValueError, RuntimeError) as error:
            return self._fallback(key, 'unreadable', error)
        if document is None:
            self._remember(key, read, None)
            return ConfigAbsent()
        try:
            found = self._valid(path, document)
        except ValueError as error:
            return self._fallback(key, 'invalid', error, _version(document))
        self._remember(key, read, found)
        return found.model_copy(deep=True)

    def _valid(self, path: str, document: AssetDocument) -> ConfigValid:
        content = document.content
        value = parse_document(path, content, max_bytes=self.config.max_file_bytes)
        return ConfigValid(
            value=value,
            version=_version(document),
        )

    @override
    def parse_config(self, content: str) -> dict[str, JsonValue]:
        return parse_document('.json', content, max_bytes=self.config.max_file_bytes)

    @override
    async def write_config(
        self,
        source: str,
        name: ConfigName,
        turn: TurnScope,
        content: str,
        *,
        expected_version: str | None,
    ) -> ConfigValid:
        path = self._document_path(source, name)
        scope = self.config.binding(source, turn)
        if (
            path is None
            or scope is None
            or not self.config.sources[source].reads_documents(turn)
        ):
            raise AssetError(f'asset source {source!r} takes no {name} document')
        parse_document(path, content, max_bytes=self.config.max_file_bytes)
        await self.sources[source].write(
            path,
            scope,
            content,
            expected_version=expected_version,
        )
        self.invalidate(source)
        self.reads += 1
        read = self.reads
        document = await self.sources[source].read_document(
            path,
            scope,
            max_bytes=self.config.max_file_bytes,
        )
        if document is None or document.content != content:
            raise AssetError('the written document did not read back')
        found = self._valid(path, document)
        self._remember((source, name, _scope_key(scope)), read, found)
        return found.model_copy(deep=True)

    @override
    async def read_one(
        self,
        source: str,
        path: str,
        scope: Mapping[str, JsonValue],
    ) -> AssetDocument | None:
        self.config.resolve_source(source)
        return await self.sources[source].read(path, scope)

    @override
    async def load(
        self,
        source: str,
        kind: AssetKind,
        name: str,
        scope: Mapping[str, JsonValue],
    ) -> Asset | None:
        meta = next(
            (
                item
                for item in await self.inventory(source, kind, scope)
                if item.name == name
            ),
            None,
        )
        if meta is None:
            return None
        document = await self.read_one(source, meta.path, scope)
        if document is None:
            return None
        if len(document.content.encode()) > self.config.max_file_bytes:
            raise AssetError('asset is too large; refresh the inventory')
        asset = parse(source, kind, meta.path, document.content)
        asset = asset.model_copy(update={'meta': bounded(asset.meta, self.config)})
        if asset.meta.name != name:
            raise AssetError('asset name changed; refresh the inventory')
        return asset
