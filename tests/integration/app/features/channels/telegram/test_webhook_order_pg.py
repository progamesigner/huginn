"""A webhook answers for a stored message, and its worker waits until it has."""

import asyncio
from collections.abc import Sequence
from unittest.mock import patch

import pytest
from sqlalchemy import select

from app.contracts.channels import InboundMessage
from app.contracts.runs import QueuedTurn
from app.features.channels.telegram.inbox import TelegramInbox
from app.features.runs.background import TurnWorker
from app.features.runs.sources.sqlalchemy import TurnInputRecord

from .test_crash_recovery_pg import Bot, Model, says

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures('_migrated')]


async def test_a_webhook_stores_then_settles_then_lets_the_worker_claim(
    database_url: str,
    redis_url: str,
) -> None:
    bot, order = Bot(database_url, redis_url), list[str]()
    settle, claim = TelegramInbox.settle, TurnWorker._claim

    async with bot.running(Model(says('hi'))) as process:

        async def settling(
            inbox: TelegramInbox,
            messages: Sequence[InboundMessage],
        ) -> None:
            async with process.database.session() as session:
                stored = await session.scalar(
                    select(TurnInputRecord.id).where(
                        TurnInputRecord.channel == bot.name,
                    ),
                )
            order.append('stored' if stored is not None else 'missing')
            # Long enough for a worker that does not wait to win.
            await asyncio.sleep(0.2)
            await settle(inbox, tuple(messages))
            order.append('settled')

        async def claiming(
            worker: TurnWorker,
            topic: bool | None,
            sources: tuple[str, ...],
        ) -> QueuedTurn | None:
            turn = await claim(worker, topic, sources)
            if turn is not None:
                order.append('claimed')
            return turn

        with (
            patch.object(TelegramInbox, 'settle', settling),
            patch.object(TurnWorker, '_claim', claiming),
            patch('app.features.runs.services.SETTLE', 5),
        ):
            await process.receive(1, 'hello')
            await bot.heard(1)
    assert order[:3] == ['stored', 'settled', 'claimed']
