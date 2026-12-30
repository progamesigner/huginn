import asyncio
from collections.abc import AsyncIterator
from uuid import uuid4

import pytest

from app.features.channels.telegram.rooms import TelegramRooms
from lib.database import DatabaseManager

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures('_migrated')]


@pytest.fixture
async def rooms(database_url: str) -> AsyncIterator[TelegramRooms]:
    sessions = DatabaseManager({None: database_url})
    try:
        yield TelegramRooms(sessions)
    finally:
        await sessions.dispose()


async def test_enrollment_and_verification_are_scoped_to_each_bot(
    rooms: TelegramRooms,
) -> None:
    chat = str(uuid4())

    async def apply(
        channel: str,
        action: str,
        event: int,
        user: str = '1',
    ) -> bool | None:
        return await rooms.apply(
            chat=chat,
            channel=channel,
            action=action,
            event=event,
            user=user,
        )

    assert await rooms.primary(chat) is None
    assert not await apply('a', 'verify', 1, '2')
    assert await rooms.primary(chat) is None
    assert not await apply('a', 'leave', 2)
    assert not await apply('a', 'join', 1)
    assert await apply('z', 'join', 10)
    assert await apply('a', 'join', 3)
    assert await apply('b', 'join', 4)
    assert list((await rooms.roster(chat, '1')).items()) == [
        ('z', True),
        ('a', True),
        ('b', True),
    ]
    assert await apply('a', 'verify', 5, '2')
    assert not await apply('a', 'verify', 5, '3')
    assert await apply('a', 'join', 6)
    assert await rooms.roster(chat, '2') == {'z': False, 'a': True, 'b': False}
    assert not any((await rooms.roster(chat, '3')).values())
    assert await rooms.roster(str(uuid4()), '1') == {}
    assert await apply('a', 'leave', 8)
    assert not await apply('a', 'join', 7)
    assert list(await rooms.roster(chat, '2')) == ['z', 'b']
    assert await apply('a', 'join', 9, '3')
    assert not await apply('a', 'verify', 5, '2')
    assert list(await rooms.roster(chat, '2')) == ['z', 'b', 'a']
    assert not (await rooms.roster(chat, '2'))['a']
    assert not (await rooms.roster(chat, '1'))['a']


async def test_primary_survives_an_empty_room(rooms: TelegramRooms) -> None:
    chat = str(uuid4())

    async def apply(channel: str, action: str, event: int) -> bool | None:
        return await rooms.apply(
            chat=chat,
            channel=channel,
            action=action,
            event=event,
            user='1',
        )

    assert all(await asyncio.gather(apply('a', 'join', 1), apply('b', 'join', 2)))
    primary, other = await rooms.roster(chat, '1')
    assert await rooms.primary(chat) == primary
    assert not await apply(primary, 'leave', 3)
    assert await apply(other, 'leave', 4)
    assert not await apply(primary, 'leave', 3)
    assert await apply(primary, 'leave', 5)
    assert not await apply(other, 'join', 6)
    assert await rooms.roster(chat, '1') == {}
    assert await rooms.primary(chat) == primary
    assert await apply(primary, 'join', 7)
    assert not await apply(other, 'join', 6)
    assert await apply(other, 'join', 8)


async def test_concurrent_redelivery_commits_once(rooms: TelegramRooms) -> None:
    chat = str(uuid4())

    async def join() -> bool | None:
        return await rooms.apply(
            chat=chat,
            channel='a',
            action='join',
            event=1,
            user='1',
        )

    results = await asyncio.gather(join(), join())
    assert results.count(True) == results.count(None) == 1


async def test_concurrent_joins_cannot_exceed_the_cap(rooms: TelegramRooms) -> None:
    chat = str(uuid4())

    async def join(channel: str, event: int) -> bool | None:
        return await rooms.apply(
            chat=chat,
            channel=channel,
            action='join',
            event=event,
            user='1',
            max_agents=1,
        )

    assert set(await asyncio.gather(join('a', 1), join('b', 2))) == {False, True}
    (primary,) = await rooms.roster(chat, '1')
    assert await rooms.apply(
        chat=chat,
        channel=primary,
        action='verify',
        event=3,
        user='2',
    )
    assert await join(primary, 4)
    assert await rooms.roster(chat, '2') == {primary: True}


async def test_members_can_verify_out_of_order_without_reacting_to_replays(
    rooms: TelegramRooms,
) -> None:
    chat = str(uuid4())

    async def apply(action: str, event: int, user: str = '1') -> bool | None:
        return await rooms.apply(
            chat=chat,
            channel='a',
            action=action,
            event=event,
            user=user,
        )

    assert await apply('join', 100)
    assert await apply('verify', 102, '3')
    assert await apply('verify', 101, '2')
    assert await apply('verify', 101, '2') is None
    assert await apply('join', 100) is None
    for user in ('1', '2', '3'):
        assert await rooms.roster(chat, user) == {'a': True}
    assert await apply('leave', 103)
    assert await apply('join', 104)
    assert await apply('verify', 101, '2') is None
    assert await rooms.roster(chat, '2') == {'a': False}


@pytest.mark.parametrize('action', ['join', 'leave'])
async def test_unchanged_roster_preserves_pending_verification(
    rooms: TelegramRooms,
    action: str,
) -> None:
    chat = str(uuid4())

    async def apply(
        channel: str,
        command: str,
        event: int,
        user: str = '1',
    ) -> bool | None:
        return await rooms.apply(
            chat=chat,
            channel=channel,
            action=command,
            event=event,
            user=user,
        )

    assert await apply('a', 'join', 99)
    assert await apply('b', 'join', 100)
    assert await apply('a', 'verify', 103)
    assert await apply('a', action, 102) is (action == 'join')
    assert await apply('a', 'verify', 101, '2')
    assert await apply('a', action, 102) is None
    assert await apply('a', 'verify', 103) is None
    assert await rooms.roster(chat, '2') == {'a': True, 'b': False}


async def test_refused_verification_cannot_cancel_a_pending_join(
    rooms: TelegramRooms,
) -> None:
    chat = str(uuid4())

    async def apply(command: str, event: int, user: str) -> bool | None:
        return await rooms.apply(
            chat=chat,
            channel='a',
            action=command,
            event=event,
            user=user,
        )

    assert await apply('verify', 103, '2') is False
    assert await apply('join', 100, '1')
    assert await apply('verify', 103, '2') is None
    assert await rooms.roster(chat, '2') == {'a': False}
    assert await apply('verify', 104, '2')
