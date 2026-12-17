import asyncio
from collections.abc import AsyncGenerator, Generator
from contextlib import aclosing, contextmanager
from typing import override

from sqlalchemy import event as sa_event
from sqlalchemy.ext.asyncio import AsyncSession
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
_HOOKED_SIGNALS_KEY = '_hooked_signals'


def schedule_signal(session: object, key: str) -> None:
    """Notify an in-process signal key once the current DB transaction commits."""
    if not isinstance(session, AsyncSession):
        SIGNALS.notify(key)
        return
    pending = session.info.setdefault(_PENDING_SIGNALS_KEY, set())
    if isinstance(pending, set):
        pending.add(key)
    if session.info.get(_HOOKED_SIGNALS_KEY):
        return
    session.info[_HOOKED_SIGNALS_KEY] = True
    sync = session.sync_session

    def _flush(_sync_session: object) -> None:
        keys = session.info.pop(_PENDING_SIGNALS_KEY, None)
        if isinstance(keys, set):
            for item in keys:
                SIGNALS.notify(item)

    def _clear(_sync_session: object) -> None:
        session.info.pop(_PENDING_SIGNALS_KEY, None)

    sa_event.listen(sync, 'after_commit', _flush)
    sa_event.listen(sync, 'after_rollback', _clear)
