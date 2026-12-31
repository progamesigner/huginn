import asyncio
from collections import defaultdict
from unittest.mock import MagicMock
from uuid import UUID

import pytest
from pydantic import SecretStr
from sqlalchemy import delete

from app.features.channels.telegram.config import TelegramChannelConfig
from app.features.channels.telegram.outbox import TelegramOutbox
from app.features.conversations.delivery import Delivery, DeliveryError, DeliveryPlan
from app.features.conversations.events import EventDraft
from app.features.conversations.repositories.delivery import DeliveryRepository
from app.features.conversations.sources.sqlalchemy import ConversationRecord
from lib.database import DatabaseManager
from lib.guid import GUIDManager
from tests.helpers.clock import FakeClock
from tests.integration.app.features.conversations.test_event_store_pg import (
    _chat,
    _events,
)

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures('_migrated')]


class Telegram:
    """Runs the senders a server starts, against chats that this test queues for."""

    def __init__(self, database: DatabaseManager) -> None:
        self.database = database
        self.chats = list[UUID]()
        self.sent = defaultdict[str, list[str]](list)
        self.slow = asyncio.Event()
        self.arrived = asyncio.Event()
        self.refused = set[str]()
        self.busy = set[str]()
        self.together = 0
        config = MagicMock()
        config.section.return_value.root = {
            'event-test': TelegramChannelConfig(
                kind='telegram',
                token=SecretStr('token'),
                secret_token=SecretStr('secret'),
                agent='scout',
            ),
        }
        self.outbox = TelegramOutbox(
            lambda: config,
            lambda: database,
            GUIDManager(),
            MagicMock(),
            MagicMock(),
            MagicMock(),
            clock=FakeClock(),
        )
        self.outbox.send = self.send

    async def send(self, delivery: Delivery) -> str:
        chat, text = delivery.external_chat_id, str(delivery.plan.payload['text'])
        assert chat not in self.busy
        self.busy.add(chat)
        self.together = max(self.together, len(self.busy))
        try:
            if text.startswith('slow'):
                await self.slow.wait()
            await asyncio.sleep(0.05)
            if text.startswith('refused') and text not in self.refused:
                self.refused.add(text)
                raise DeliveryError('ConnectError', retryable=True)
            self.sent[chat].append(text)
            self.arrived.set()
            return str(delivery.id)
        finally:
            self.busy.remove(chat)

    async def queue(self, chat: UUID, thread: str, *texts: str) -> None:
        async with self.database.transaction() as session:
            conversation = await _events(session).open_conversation(chat, thread)
            event = (
                await _events(session).append(
                    conversation.id,
                    [EventDraft(author='system')],
                )
            )[0]
            await DeliveryRepository(session, GUIDManager()).enqueue(
                event.id,
                [DeliveryPlan(operation='message', payload={'text': t}) for t in texts],
            )

    async def chat(self) -> UUID:
        async with self.database.transaction() as session:
            chat = await _chat(session)
        self.chats.append(chat)
        return chat

    async def until(self, count: int) -> None:
        async with asyncio.timeout(20):
            while sum(map(len, self.sent.values())) < count:
                self.arrived.clear()
                await self.arrived.wait()

    async def close(self) -> None:
        self.slow.set()
        await self.outbox.dispose()
        async with self.database.transaction() as session:
            await session.execute(
                delete(ConversationRecord).where(ConversationRecord.id.in_(self.chats)),
            )
        await self.database.dispose()


async def test_a_slow_chat_does_not_hold_up_another(database_url: str) -> None:
    telegram = Telegram(DatabaseManager({None: database_url}))
    try:
        await telegram.queue(await telegram.chat(), '', 'slow')
        await telegram.outbox.start()
        await telegram.queue(await telegram.chat(), '', 'quick')
        await telegram.until(1)
        assert list(telegram.sent.values()) == [['quick']]
    finally:
        await telegram.close()


async def test_senders_keep_the_order_of_a_chat_and_send_each_message_once(
    database_url: str,
) -> None:
    telegram = Telegram(DatabaseManager({None: database_url}))
    try:
        chats = [await telegram.chat() for _ in range(3)]
        for number in range(4):
            for chat in chats:
                name = 'refused' if number == 1 else 'sent'
                for thread in ('', '7'):
                    texts = [f'{name} {thread}/{number}.{part}' for part in range(2)]
                    await telegram.queue(chat, thread, *texts)
        await telegram.outbox.start()
        for number in range(4, 8):
            for chat in chats:
                for thread in ('', '7'):
                    await telegram.queue(chat, thread, f'sent {thread}/{number}.0')
        await telegram.until(3 * 2 * (4 * 2 + 4))
        await asyncio.sleep(0.2)
        assert telegram.together > 1
        for sent in telegram.sent.values():
            assert len(sent) == 24
            for thread in ('', '7'):
                order = [
                    text.partition('/')[2]
                    for text in sent
                    if text.partition(' ')[2].startswith(f'{thread}/')
                ]
                assert order == sorted(set(order))
                assert len(order) == 12
    finally:
        await telegram.close()
