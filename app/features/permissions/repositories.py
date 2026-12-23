from collections.abc import Callable
from typing import override

from pydantic import JsonValue
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert

from lib.database import DatabaseContract
from lib.guid import GUIDContract
from lib.temporal import ClockContract

from .contracts import DocumentStore
from .entities import DocumentKey, StoredDocument
from .sources.sqlalchemy import ConfigDocumentRecord


class DocumentRepository(DocumentStore):
    def __init__(
        self,
        database: Callable[[], DatabaseContract],
        guid: GUIDContract,
        clock: ClockContract,
    ) -> None:
        self.database = database
        self.guid = guid
        self.clock = clock

    @override
    async def find(self, key: DocumentKey) -> StoredDocument | None:
        async with self.database().session() as session:
            row = await session.scalar(
                select(ConfigDocumentRecord).filter_by(**key.model_dump()),
            )
            if row is None:
                return None
            return StoredDocument(
                value=row.value,
                version=row.version,
                revision=row.revision,
            )

    @override
    async def save(
        self,
        key: DocumentKey,
        value: dict[str, JsonValue] | None,
        version: str | None,
        *,
        seen: int,
    ) -> bool:
        values = {'value': value, 'version': version, 'updated_at': self.clock.now()}
        async with self.database().transaction() as session:
            if seen:
                statement = (
                    update(ConfigDocumentRecord)
                    .filter_by(**key.model_dump(), revision=seen)
                    .values(**values, revision=seen + 1)
                    .returning(ConfigDocumentRecord.id)
                )
            else:
                statement = (
                    insert(ConfigDocumentRecord)
                    .values(
                        id=self.guid.generate(),
                        **key.model_dump(),
                        **values,
                        revision=1,
                    )
                    .on_conflict_do_nothing()
                    .returning(ConfigDocumentRecord.id)
                )
            return await session.scalar(statement) is not None
