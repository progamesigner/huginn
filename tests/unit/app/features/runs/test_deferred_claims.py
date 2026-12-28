"""Which claims may reach the disk late, and what a webhook holds back."""

import asyncio
from collections.abc import Callable
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from pydantic import JsonValue

from app.contracts.runs import QueuedTurn, RunClaim, TurnSource
from app.features.messages.providers import http_source
from app.features.runs.background import TurnWorker
from app.features.runs.services import SETTLE, Signals
from app.features.triggers.providers import trigger_source
from app.providers.contributions import _continuations, _jobs, _schedules
from lib.container import ContainerContract
from tests.helpers.logging import make_logger


def _turn(prompt: str = 'hello', payload: JsonValue = None) -> QueuedTurn:
    claim = RunClaim(run=uuid4(), number=1)
    return QueuedTurn(
        claim,
        'any:',
        prompt,
        None,
        abandoned=False,
        failures=0,
        payload=payload,
    )


def _policy(agent: str | None) -> JsonValue:
    return {'request': {'policy': {'agent': agent}}}


@pytest.mark.parametrize('build', [_jobs, _continuations, _schedules, trigger_source])
def test_a_command_is_fetched_only_under_a_durable_claim(
    build: Callable[[ContainerContract], TurnSource],
) -> None:
    source = build(MagicMock())
    assert source.deferred(_turn())
    assert not source.deferred(_turn('/plan trip'))


@pytest.mark.parametrize(
    ('prompt', 'payload', 'deferred'),
    [
        ('hello', _policy('scout'), True),
        ('/plan trip', _policy('scout'), False),
        ('hello', _policy(None), False),
        ('hello', None, False),
        ('hello', {'request': []}, False),
    ],
    ids=['fixed', 'command', 'router', 'missing', 'malformed'],
)
def test_an_http_turn_asks_a_router_only_under_a_durable_claim(
    prompt: str,
    payload: JsonValue,
    deferred: bool,
) -> None:
    assert http_source(MagicMock()).deferred(_turn(prompt, payload)) is deferred


def test_a_source_that_says_nothing_claims_durably() -> None:
    assert not TurnSource('new:', lambda: True, MagicMock()).deferred(_turn())


async def test_claims_wait_for_the_webhooks_already_under_way() -> None:
    signals, order = Signals(), list[str]()

    async def claim() -> None:
        await signals.accepted()
        order.append('claim')

    with signals.accepting():
        claiming = asyncio.create_task(claim())
        for _ in range(5):
            await asyncio.sleep(0)
        order.append('settle')
    await claiming
    assert order == ['settle', 'claim']


async def test_a_stuck_webhook_does_not_stop_claims() -> None:
    signals = Signals()
    with signals.accepting():
        async with asyncio.timeout(SETTLE * 20):
            await signals.accepted()


async def test_a_failed_webhook_lets_claims_go_on() -> None:
    signals = Signals()
    with pytest.raises(ConnectionError), signals.accepting():
        raise ConnectionError
    assert not signals.webhooks


async def test_turns_that_wait_together_wait_once_for_webhooks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr('app.features.runs.services.SETTLE', 60)
    signals, order = Signals(), list[str]()
    turns = [_turn() for _ in range(32)]
    later, drained = signals.accepting(), asyncio.Event()
    looked = asyncio.Event()

    async def claim(*_: object) -> QueuedTurn | None:
        if not looked.is_set():
            looked.set()
            return None
        if not order:
            return None
        if len(turns) == 32:
            # A second webhook starts while the worker takes what is due.
            later.__enter__()
        if not turns:
            drained.set()
            return None
        order.append('claimed')
        return turns.pop()

    worker = TurnWorker(
        (),
        MagicMock(),
        MagicMock(),
        lambda: None,
        signals,
        MagicMock(),
        MagicMock(),
        make_logger(),
    )
    monkeypatch.setattr(worker, '_claim', claim)
    monkeypatch.setattr(worker, '_process', AsyncMock())
    working = asyncio.create_task(worker._work(topic=True, limit=32, sources=()))
    try:
        await looked.wait()
        with signals.accepting():
            signals.queued.fire()
            await asyncio.sleep(0.02)
            order.append('settled')
        async with asyncio.timeout(5):
            await drained.wait()
        assert order == ['settled', *['claimed'] * 32]
    finally:
        later.__exit__(None, None, None)
        working.cancel()
        await asyncio.gather(working, return_exceptions=True)
