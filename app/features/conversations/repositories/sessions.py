from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.features.conversations.sources.sqlalchemy import (
    EventConversationRecord,
    EventSessionRecord,
)
from lib.guid import GUIDContract


@dataclass(frozen=True)
class ResumedSession:
    external_session_id: str
    through_seq: int


class EventSessionRepository:
    """Execution input coverage; upgrade backfills approximate with last_seq."""

    def __init__(self, session: AsyncSession, guid: GUIDContract) -> None:
        self.session = session
        self.guid = guid

    async def read(
        self,
        conversation: UUID,
        agent: str,
        executor: str,
    ) -> ResumedSession | None:
        row = (
            await self.session.execute(
                select(
                    EventSessionRecord.external_session_id,
                    EventSessionRecord.through_seq,
                    EventConversationRecord.last_seq,
                )
                .join(
                    EventConversationRecord,
                    EventConversationRecord.id == EventSessionRecord.conversation_id,
                )
                .where(
                    EventSessionRecord.conversation_id == conversation,
                    EventSessionRecord.agent == agent,
                    EventSessionRecord.executor == executor,
                ),
            )
        ).one_or_none()
        if row is None or row.through_seq is None or row.through_seq > row.last_seq:
            return None
        return (
            ResumedSession(row.external_session_id, row.through_seq)
            if isinstance(row.external_session_id, str)
            else None
        )

    async def write(
        self,
        conversation: UUID,
        agent: str,
        executor: str,
        external: str,
        through_seq: int,
    ) -> None:
        statement = insert(EventSessionRecord).values(
            id=self.guid.generate(),
            conversation_id=conversation,
            agent=agent,
            executor=executor,
            external_session_id=external,
            through_seq=through_seq,
        )
        await self.session.execute(
            statement.on_conflict_do_update(
                index_elements=[
                    EventSessionRecord.conversation_id,
                    EventSessionRecord.agent,
                    EventSessionRecord.executor,
                ],
                set_={'external_session_id': external, 'through_seq': through_seq},
                where=(EventSessionRecord.through_seq.is_(None))
                | (EventSessionRecord.through_seq <= through_seq),
            ),
        )

    async def forget(
        self,
        conversation: UUID,
        agent: str,
        executor: str,
        external: str,
    ) -> None:
        """Drop the stored session, unless another one has taken its place."""
        await self.session.execute(
            delete(EventSessionRecord).where(
                EventSessionRecord.conversation_id == conversation,
                EventSessionRecord.agent == agent,
                EventSessionRecord.executor == executor,
                EventSessionRecord.external_session_id == external,
            ),
        )
