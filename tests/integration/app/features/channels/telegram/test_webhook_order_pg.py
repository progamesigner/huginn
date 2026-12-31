"""A webhook answers for a stored message, and its worker waits until it has."""

import asyncio
from unittest.mock import patch

import pytest
from sqlalchemy import select

from app.contracts.channels import InboundMessage
from app.contracts.runs import QueuedTurn
from app.features.channels.telegram.inbox import TelegramInbox
from app.features.runs.background import TurnWorker
from app.features.runs.services import Signals
from app.features.runs.sources.sqlalchemy import TurnInputRecord

from .test_crash_recovery_pg import Bot, Model, says

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures('_migrated')]


async def test_a_webhook_stores_then_settles_then_lets_the_worker_claim(
    database_url: str,
    redis_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot, order = Bot(database_url, redis_url), list[str]()
    settle, claim = TelegramInbox.settle, TurnWorker._claim

    idle, waiting = asyncio.Event(), asyncio.Event()
    accepted = Signals.accepted
    topic_worker = None

    async def claiming(
        worker: TurnWorker,
        topic: bool | None,
        sources: tuple[str, ...],
    ) -> QueuedTurn | None:
        nonlocal topic_worker
        wake = worker.signals.queued.current()
        turn = await claim(worker, topic, sources)
        if turn is not None:
            order.append('claimed')
        elif topic and not wake.is_set():
            topic_worker = asyncio.current_task()
            idle.set()
        return turn

    async def accepting(signals: Signals) -> None:
        if asyncio.current_task() is topic_worker and signals.webhooks:
            waiting.set()
        await accepted(signals)

    monkeypatch.setattr(TurnWorker, '_claim', claiming)
    monkeypatch.setattr(Signals, 'accepted', accepting)
    monkeypatch.setattr('app.features.runs.services.SETTLE', 5)
    async with bot.running(Model(says('hi'))) as process:

        async def settling(
            inbox: TelegramInbox,
            message: InboundMessage,
        ) -> None:
            async with process.database.session() as session:
                stored = await session.scalar(
                    select(TurnInputRecord.id).where(
                        TurnInputRecord.channel == bot.name,
                    ),
                )
            order.append('stored' if stored is not None else 'missing')
            await asyncio.wait_for(waiting.wait(), 5)
            await settle(inbox, message)
            order.append('settled')

        with patch.object(TelegramInbox, 'settle', settling):
            await asyncio.wait_for(idle.wait(), 8)
            await process.receive(1, 'hello')
            await bot.heard(1)
    assert order[:3] == ['stored', 'settled', 'claimed']
