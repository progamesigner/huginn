import asyncio
from collections.abc import AsyncGenerator, Generator
from contextlib import aclosing, contextmanager
from typing import override

from sqlalchemy import event as sa_event
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session, SessionTransaction
from starlette.types import Message, Send

from lib.observability import Logger
from lib.router import EventSourceResponse, Request

from .exceptions import AppError, InternalServerError
from .renderers import problem_response

_SEND_TIMEOUT = 30.0


async def problem_stream(
    source: AsyncGenerator[str],
    request: Request,
    logger: Logger,
) -> AsyncGenerator[str]:
    async with aclosing(source):
        try:
            async for frame in source:
                yield frame
        except AppError as error:
            response = problem_response(
                request,
                error.status,
                error.code,
                error.message,
                headers=error.headers,
                links=error.links,
            )
            yield f'event: problem\ndata: {bytes(response.body).decode()}\n\n'
        except Exception:
            logger.exception('Event stream interrupted')
            error = InternalServerError('Stream interrupted')
            response = problem_response(
                request,
                error.status,
                error.code,
                error.message,
                headers=error.headers,
                links=error.links,
            )
            yield f'event: problem\ndata: {bytes(response.body).decode()}\n\n'


class EventResponse(EventSourceResponse):
    @override
    async def stream_response(self, send: Send) -> None:
        async def bounded_send(message: Message) -> None:
            async with asyncio.timeout(_SEND_TIMEOUT):
                await send(message)

        try:
            await super().stream_response(bounded_send)
        finally:
            iterator = self.body_iterator
            if isinstance(iterator, AsyncGenerator):
                await iterator.aclose()


def accepts_events(header: str) -> bool:
    for item in header.split(','):
        media, *parameters = item.split(';')
        if media.strip().lower() != 'text/event-stream':
            continue
        quality = 1.0
        for parameter in parameters:
            name, _, value = parameter.partition('=')
            if name.strip().lower() == 'q':
                try:
                    quality = float(value.strip())
                except ValueError:
                    quality = 0.0
        if 0 < quality <= 1:
            return True
    return False


class SignalHub:
    """In-process key-scoped wakeup signals."""

    def __init__(self) -> None:
        self._waiters = dict[str, set[asyncio.Event]]()

    def notify(self, key: str) -> None:
        events = self._waiters.get(key)
        if events:
            for item in tuple(events):
                item.set()

    @contextmanager
    def subscribe(self, key: str) -> Generator[asyncio.Event]:
        item = asyncio.Event()
        bucket = self._waiters.setdefault(key, set())
        bucket.add(item)
        try:
            yield item
        finally:
            bucket.discard(item)
            if not bucket:
                self._waiters.pop(key, None)


SIGNALS = SignalHub()
_PENDING_SIGNALS_KEY = '_pending_signals'


def _commit_signals(session: Session) -> None:
    transaction = session.get_nested_transaction() or session.get_transaction()
    if transaction is None:
        return
    pending = session.info[_PENDING_SIGNALS_KEY]
    keys = pending.pop(transaction, set())
    if transaction.parent is not None:
        pending.setdefault(transaction.parent, set()).update(keys)
        return
    for key in keys:
        SIGNALS.notify(key)


def _discard_signals(session: Session, transaction: SessionTransaction) -> None:
    session.info[_PENDING_SIGNALS_KEY].pop(transaction, None)


def schedule_signal(session: object, key: str) -> None:
    """Notify an in-process signal key once the current DB transaction commits."""
    if not isinstance(session, AsyncSession):
        SIGNALS.notify(key)
        return
    sync = session.sync_session
    transaction = (
        sync.get_nested_transaction() or sync.get_transaction() or sync.begin()
    )
    if _PENDING_SIGNALS_KEY not in sync.info:
        sync.info[_PENDING_SIGNALS_KEY] = {}
        sa_event.listen(sync, 'after_commit', _commit_signals)
        sa_event.listen(sync, 'after_transaction_end', _discard_signals)
    sync.info[_PENDING_SIGNALS_KEY].setdefault(transaction, set()).add(key)
