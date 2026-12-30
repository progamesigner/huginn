from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config.registry import HuginnConfig
from app.core.exceptions import ForbiddenTargetError
from app.features.agents.config import DEFAULTS
from app.features.channels.config import CHANNELS
from lib.database import DatabaseContract

from .config import TelegramChannelConfig
from .sources.sqlalchemy import TelegramRoomRecord


def group_message_id(primary: str, bot: str, number: str) -> str:
    # In basic groups Telegram assigns message numbers separately for each bot.
    return number if primary == bot else f'{bot}:{number}'


def bot_message_number(primary: str, bot: str, stored: str) -> str | None:
    owner, separator, number = stored.rpartition(':')
    if (
        (owner if separator else primary) != bot
        or not number.isascii()
        or not number.isdecimal()
    ):
        return None
    return number


async def verified_group_agents(
    session: AsyncSession,
    config: HuginnConfig,
    channel: str,
    chat: str,
    user: int,
) -> frozenset[str]:
    room = await session.scalar(
        select(TelegramRoomRecord)
        .where(TelegramRoomRecord.chat == chat)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True),
    )
    if (
        room is None
        or room.primary_channel != channel
        or not room.active
        or room.active[0] != channel
        or not config.section(DEFAULTS).discussion.allows_agents(len(room.active))
    ):
        raise ForbiddenTargetError('Group access denied')
    channels = config.section(CHANNELS).root
    agents = set[str]()
    for name in room.active:
        bot = channels.get(name)
        if (
            not isinstance(bot, TelegramChannelConfig)
            or not bot.agent
            or not bot.allows_group_user(user)
            or str(user) not in room.verified.get(name, ())
        ):
            raise ForbiddenTargetError('Group access denied')
        agents.add(bot.agent)
    return frozenset(agents)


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
    ) -> bool | None:
        if action not in ('join', 'verify', 'leave'):
            return False

        async with self.sessions.transaction() as session:
            await session.execute(
                insert(TelegramRoomRecord)
                .values(
                    id=uuid4(),
                    chat=chat,
                    active=[],
                    verified={},
                    verify_after={},
                    last_event={},
                )
                .on_conflict_do_nothing(index_elements=['chat']),
            )
            room = (
                await session.scalars(
                    select(TelegramRoomRecord)
                    .where(TelegramRoomRecord.chat == chat)
                    .with_for_update(key_share=True),
                )
            ).one()
            users = room.verified.get(channel, {})
            if action == 'verify':
                if event <= room.verify_after.get(channel, 0):
                    return None
                if channel not in room.active:
                    # A refused verification must not suppress an earlier join still in transit.
                    room.verify_after = {**room.verify_after, channel: event}
                    return False
                # Verifying one member must not supersede another member's earlier command.
                if event <= users.get(user, 0) or event in users.values():
                    return None
                room.verified = {**room.verified, channel: {**users, user: event}}
                return True
            if event <= room.last_event.get(channel, 0):
                return None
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
                room.verify_after = {
                    **room.verify_after,
                    channel: max(event, room.verify_after.get(channel, 0)),
                }

            if action == 'leave':
                if channel == room.primary_channel and len(room.active) > 1:
                    return False
                room.active = [name for name in room.active if name != channel]
                room.verified = {name: room.verified[name] for name in room.active}
            elif event > users.get(user, 0):
                room.verified = {**room.verified, channel: {**users, user: event}}
            return True
