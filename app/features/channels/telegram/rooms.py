from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from lib.database import DatabaseContract

from .sources.sqlalchemy import TelegramRoomRecord


class TelegramRooms:
    def __init__(self, sessions: DatabaseContract) -> None:
        self.sessions = sessions

    async def primary(self, chat: str) -> str | None:
        async with self.sessions.session() as session:
            return await session.scalar(
                select(TelegramRoomRecord.primary_channel).where(
                    TelegramRoomRecord.chat == chat,
                ),
            )

    async def roster(self, chat: str, user: str) -> dict[str, bool]:
        async with self.sessions.session() as session:
            room = await session.scalar(
                select(TelegramRoomRecord).where(TelegramRoomRecord.chat == chat),
            )
            if room is None:
                return {}
            return {channel: user in room.verified[channel] for channel in room.active}

    async def apply(
        self,
        *,
        chat: str,
        channel: str,
        user: str,
        action: str,
        event: int,
        max_agents: int | None = None,
    ) -> bool:
        if action not in ('join', 'verify', 'leave'):
            return False

        async with self.sessions.transaction() as session:
            await session.execute(
                insert(TelegramRoomRecord)
                .values(id=uuid4(), chat=chat, active=[], verified={}, last_event={})
                .on_conflict_do_nothing(index_elements=['chat']),
            )
            room = (
                await session.scalars(
                    select(TelegramRoomRecord)
                    .where(TelegramRoomRecord.chat == chat)
                    .with_for_update(key_share=True),
                )
            ).one()
            if event <= room.last_event.get(channel, 0):
                return False
            # A refused command must stay refused if redelivered after the roster changes.
            room.last_event = {**room.last_event, channel: event}

            if channel not in room.active:
                if action != 'join':
                    return False
                if not room.active and room.primary_channel not in (None, channel):
                    return False
                if max_agents is not None and len(room.active) >= max_agents:
                    return False
                if room.primary_channel is None:
                    room.primary_channel = channel
                room.active = [*room.active, channel]

            if action == 'leave':
                if channel == room.primary_channel and len(room.active) > 1:
                    return False
                room.active = [name for name in room.active if name != channel]
                room.verified = {name: room.verified[name] for name in room.active}
            else:
                users = room.verified.get(channel, [])
                if user not in users:
                    room.verified = {**room.verified, channel: [*users, user]}
            return True
