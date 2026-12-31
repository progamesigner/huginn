import asyncio
import re
import traceback
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from math import isfinite
from pathlib import PurePath
from random import SystemRandom
from typing import cast
from uuid import UUID

import httpx2
from pydantic import JsonValue, ValidationError
from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.ext.asyncio import AsyncSession

from app.contracts.channels import MessageDeliveryUncertainError, MessageNotSentError
from app.core.streaming import SIGNALS
from lib.database import DatabaseContract
from lib.guid import GUIDContract
from lib.observability import create_logger, redact

from .delivery import Delivery, DeliveryError
from .repositories.delivery import DeliveryRepository

logger = create_logger(__name__)
_DRAIN_TIMEOUT = 10

type ReceiptCallback = Callable[[AsyncSession, UUID], Awaitable[None]]


def failure_diagnostic(error: Exception) -> dict[str, JsonValue]:
    message = (
        'Invalid delivery payload'
        if isinstance(error, ValidationError)
        else redact(str(error))
    )
    message = re.sub(r'\b[a-zA-Z][a-zA-Z0-9+.-]*://\S+', '[URL]', message)
    message = re.sub(
        r'(?i)\b(token|password|secret|api_key)\s*[:=]\s*[^\s,;]+',
        r'\1=[REDACTED]',
        message,
    )
    frames = list[JsonValue](
        [
            {
                'file': re.sub(r'[^A-Za-z0-9_.<>-]', '_', PurePath(frame.filename).name)
                if '://' not in frame.filename
                else '<dynamic>',
                'line': frame.lineno,
                'function': re.sub(r'[^A-Za-z0-9_.<>-]', '_', frame.name),
            }
            for frame in traceback.extract_tb(error.__traceback__)
        ],
    )
    return {
        'error_type': type(error).__name__,
        'error_message': message[:512],
        'frames': frames,
    }


class DeliveryWorker:
    def __init__(
        self,
        database: DatabaseContract,
        guid: GUIDContract,
        channel: str,
        send: Callable[[Delivery], Awaitable[str | None]],
    ) -> None:
        self.database = database
        self.guid = guid
        self.channel = channel
        self.send = send
        self.stopping = asyncio.Event()
        self.send_timeout_s = 0.0
        self.settlements = dict[asyncio.Task[ReceiptCallback | None], Delivery]()

    def stop(self) -> None:
        self.stopping.set()

    async def run(self) -> None:
        channel_key = f'outbox:{self.channel}'
        while not self.stopping.is_set():
            with SIGNALS.subscribe(channel_key) as woke:
                try:
                    delivered = await self.deliver_once()
                except Exception as error:
                    logger.warning(
                        'Delivery iteration failed',
                        exc_info=(
                            RuntimeError,
                            RuntimeError(type(error).__name__),
                            None,
                        ),
                        **failure_diagnostic(error),
                    )
                    delivered = False
                if not delivered:
                    stop_task = asyncio.create_task(self.stopping.wait())
                    wake_task = asyncio.create_task(woke.wait())
                    try:
                        await asyncio.wait(
                            (stop_task, wake_task),
                            timeout=1.0,
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                    finally:
                        stop_task.cancel()
                        wake_task.cancel()

    async def deliver_once(self) -> bool:
        delivery = None
        try:
            async with asyncio.timeout(10), self.database.transaction() as session:
                repository = DeliveryRepository(session, self.guid)
                delivery = await repository.claim(self.channel)
        except BaseException:
            # NOTE: the commit may have landed although its answer came too late
            if delivery is not None:
                await asyncio.shield(self._release(delivery))
            raise
        if delivery is None:
            return False
        self.send_timeout_s = delivery.plan.timeout_s
        started = False
        settling = False
        try:
            await asyncio.sleep(0)
            if self.stopping.is_set():
                return True
            started = True
            try:
                async with asyncio.timeout(delivery.plan.timeout_s):
                    external = await self.send(delivery)
                    if (
                        delivery.plan.operation in ('message', 'artifact')
                        and not external
                    ):
                        raise DeliveryError('MissingReceipt', ambiguous=True)
            except DeliveryError as error:
                failure = error
            except MessageDeliveryUncertainError:
                failure = DeliveryError('TelegramReceiptInvalid', ambiguous=True)
            except MessageNotSentError as error:
                failure = DeliveryError(
                    str(error)
                    if str(error) in ('ArtifactTooLarge', 'ThreadNotFound')
                    else type(error).__name__,
                )
            except (
                httpx2.ConnectError,
                httpx2.ConnectTimeout,
                httpx2.PoolTimeout,
            ) as error:
                failure = DeliveryError(type(error).__name__, retryable=True)
            except httpx2.HTTPStatusError as error:
                status = error.response.status_code
                delays = [0.0]
                if status == 429:
                    try:
                        delays.append(
                            float(error.response.headers.get('Retry-After', '0')),
                        )
                    except ValueError:
                        pass
                    try:
                        body = error.response.json()
                    except ValueError:
                        body = None
                    if isinstance(body, dict) and isinstance(
                        parameters := body.get('parameters'),
                        dict,
                    ):
                        seconds = parameters.get('retry_after')
                        if isinstance(seconds, (int, float)) and not isinstance(
                            seconds,
                            bool,
                        ):
                            try:
                                delays.append(float(seconds))
                            except OverflowError:
                                pass
                failure = DeliveryError(
                    f'HTTP_{status}',
                    retryable=status == 429,
                    ambiguous=status >= 500,
                    retry_after=max(delay for delay in delays if isfinite(delay)),
                )
            except (TimeoutError, httpx2.TransportError) as error:
                failure = DeliveryError(type(error).__name__, ambiguous=True)
            except Exception as error:
                logger.warning(
                    'Delivery failed',
                    exc_info=(RuntimeError, RuntimeError(type(error).__name__), None),
                    **failure_diagnostic(error),
                )
                failure = DeliveryError(type(error).__name__)
            else:
                settling = True
                callback = await self._settle(delivery, external=external)
                if callable(callback):
                    async with (
                        asyncio.timeout(10),
                        self.database.transaction() as session,
                    ):
                        await callback(session, delivery.event_id)
                SIGNALS.notify(f'delivery:receipt:{delivery.event_id}')
                return True
            if failure.ambiguous and delivery.plan.operation not in (
                'message',
                'artifact',
            ):
                failure = DeliveryError(
                    failure.code,
                    retryable=True,
                    retry_after=failure.retry_after,
                )
            settling = True
            callback = await self._settle(delivery, failure=failure)
            if callable(callback):
                async with asyncio.timeout(10), self.database.transaction() as session:
                    await callback(session, delivery.event_id)
            SIGNALS.notify(f'delivery:receipt:{delivery.event_id}')
            return True
        finally:
            self.send_timeout_s = 0.0
            if not started:
                await asyncio.shield(self._release(delivery))
            elif not settling:
                await asyncio.shield(self._expire_result(delivery))

    async def _settle(
        self,
        delivery: Delivery,
        *,
        external: str | None = None,
        failure: DeliveryError | None = None,
    ) -> ReceiptCallback | None:
        loop = asyncio.get_running_loop()
        budget = (
            max(0.0, (delivery.next_attempt_at - datetime.now(UTC)).total_seconds())
            if delivery.next_attempt_at is not None
            else delivery.plan.lease.total_seconds()
        )
        deadline = loop.time() + budget

        async def persist() -> ReceiptCallback | None:
            while loop.time() < deadline:
                try:
                    async with (
                        asyncio.timeout(min(10, max(0, deadline - loop.time()))),
                        self.database.transaction() as session,
                    ):
                        repository = DeliveryRepository(session, self.guid)
                        if failure is None:
                            await repository.complete(delivery, external)
                        else:
                            await repository.fail(
                                delivery,
                                failure,
                                jitter=SystemRandom().random(),
                            )
                        callback = session.info.get('delivery_receipts')
                    return (
                        cast(ReceiptCallback, callback) if callable(callback) else None
                    )
                except (TimeoutError, PoolTimeoutError, DBAPIError, OSError) as error:
                    if isinstance(error, DBAPIError):
                        code = getattr(error.orig, 'sqlstate', '') or ''
                        transient = (
                            error.connection_invalidated
                            or isinstance(error, (OperationalError, InterfaceError))
                            or (
                                isinstance(code, str)
                                and (
                                    code.startswith(('08', '40'))
                                    or code
                                    in (
                                        '57014',
                                        '55P03',
                                        '53300',
                                        '57P01',
                                        '57P02',
                                        '57P03',
                                    )
                                )
                            )
                        )
                        if not transient:
                            raise
                    logger.warning(
                        'Delivery outcome persistence failed; retrying same claim',
                        delivery_event=str(delivery.event_id),
                        claim=str(delivery.claim_token),
                    )
                    await asyncio.sleep(min(1, max(0, deadline - loop.time())))
            logger.error(
                'Delivery outcome lease expired; releasing for ambiguous recovery',
                delivery_event=str(delivery.event_id),
                claim=str(delivery.claim_token),
            )
            await self._expire_result(delivery)
            return None

        task = asyncio.create_task(persist())
        self.settlements[task] = delivery
        task.add_done_callback(lambda completed: self.settlements.pop(completed, None))
        return await asyncio.shield(task)

    async def drain(self) -> None:
        pending = dict(self.settlements)
        if not pending:
            return
        _, unfinished = await asyncio.wait(pending, timeout=_DRAIN_TIMEOUT * 0.8)
        if not unfinished:
            return
        logger.error(
            'Delivery settlement drain expired; releasing unfinished claims for ambiguous recovery',
            count=len(unfinished),
        )
        for task in unfinished:
            task.cancel()
        try:
            async with asyncio.timeout(_DRAIN_TIMEOUT * 0.2):
                await asyncio.gather(
                    *unfinished,
                    *(self._expire_result(pending[task]) for task in unfinished),
                    return_exceptions=True,
                )
        except TimeoutError:
            logger.error(
                'Delivery claim release timed out; remaining claims recover at lease expiry',
            )

    async def _expire_result(self, delivery: Delivery) -> None:
        try:
            async with asyncio.timeout(2), self.database.transaction() as session:
                await DeliveryRepository(session, self.guid).expire_claim(delivery)
        except TimeoutError, PoolTimeoutError, DBAPIError, OSError:
            logger.error(
                'Could not release delivery claim; recovery waits for lease expiry',
                delivery_event=str(delivery.event_id),
            )

    async def _release(self, delivery: Delivery) -> None:
        async with asyncio.timeout(10), self.database.transaction() as session:
            await DeliveryRepository(session, self.guid).release(delivery)
