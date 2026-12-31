import asyncio
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from uuid import UUID

from pydantic import JsonValue, SecretStr
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.ext.asyncio import AsyncSession

from app.contracts.channels import (
    DECISION_DONE,
    ActionButton,
    InboundMessage,
    MessageDeliveryUncertainError,
    MessageMutationUnavailableError,
    MessageNotSentError,
    ReplyArtifact,
    SentMessage,
)
from app.contracts.notices import Notice
from app.contracts.runs import RunClaim, RunDeliveryContract
from app.core.config.exceptions import ConfigError
from app.core.config.registry import HuginnConfig
from app.core.rendering import build_telegram_reply_markup
from app.core.streaming import SIGNALS
from app.features.blobs.contracts import BlobServiceContract
from app.features.channels.config import CHANNELS
from app.features.conversations.providers import (
    Delivery,
    DeliveryError,
    DeliveryRepository,
    DeliveryWorker,
    OutboxService,
    bind_conversation,
    check_claim,
)
from lib.database import DatabaseContract
from lib.guid import GUIDContract
from lib.temporal import ClockContract

from .config import TelegramChannelConfig, shared_channels
from .repositories import TelegramDeliveryRepository
from .rooms import TelegramRooms, bot_message_number, group_message_id

_RECEIPT_WAIT_LIMIT = 900
_SHUTDOWN_MARGIN = 10


def prepare_group_payload(
    primary: str,
    bot: str,
    payload: dict[str, JsonValue],
) -> dict[str, JsonValue]:
    result = dict(payload)
    if 'message_id' in payload:
        target = bot_message_number(primary, bot, str(payload['message_id']))
        if target is None:
            raise DeliveryError('TargetUnavailable')
        result['message_id'] = int(target)
    reply = payload.get('reply_parameters')
    if isinstance(reply, dict):
        quoted = bot_message_number(primary, bot, str(reply.get('message_id')))
        if quoted is None:
            result.pop('reply_parameters')
        else:
            result['reply_parameters'] = {**reply, 'message_id': int(quoted)}
    return result


@asynccontextmanager
async def _before_telegram() -> AsyncGenerator[None]:
    try:
        yield
    except (TimeoutError, PoolTimeoutError, DBAPIError, OSError) as error:
        # NOTE: Telegram was not called yet, so another attempt cannot send twice
        raise DeliveryError(type(error).__name__, retryable=True) from error


class TelegramOutbox:
    def __init__(
        self,
        config: Callable[[], HuginnConfig],
        database: Callable[[], DatabaseContract],
        guid: GUIDContract,
        blobs: Callable[[], BlobServiceContract],
        service: Callable[[], OutboxService],
        transport: TelegramDeliveryRepository,
        *,
        clock: ClockContract,
        runs: Callable[[], RunDeliveryContract | None] = lambda: None,
    ) -> None:
        self.runs = runs
        self.clock = clock
        self.config = config
        self.database = database
        self.guid = guid
        self.blobs = blobs
        self.service = service
        self.transport = transport
        self.workers = dict[str, DeliveryWorker]()
        self.tasks = list[asyncio.Task[None]]()

    async def start_command(self, claim: RunClaim) -> None:
        async with self.database().transaction() as session:
            await check_claim(session, claim, 'write')
            await session.execute(
                text(
                    "UPDATE agent_run SET payload=payload || jsonb_build_object('command','started') WHERE id=:run",
                ),
                {'run': claim.run},
            )

    async def _bind(
        self,
        session: AsyncSession,
        claim: RunClaim,
        message: InboundMessage,
    ) -> None:
        # A preceding /new may have ended the conversation chosen at enqueue time.
        chat = await session.scalar(
            text('SELECT chat_id FROM agent_run WHERE id=:run'),
            {'run': claim.run},
        )
        if chat is None:
            raise LookupError('Missing turn chat')
        segment = await bind_conversation(
            session,
            self.guid,
            chat,
            self.clock.now(),
            thread_key=message.thread_key,
        )
        await check_claim(session, claim, 'write')
        await session.execute(
            text('UPDATE agent_run SET conversation_id=:segment WHERE id=:run'),
            {'segment': segment.id, 'run': claim.run},
        )

    async def finish_command(
        self,
        claim: RunClaim,
        message: InboundMessage,
        notice: Notice,
    ) -> None:
        async with self.database().transaction() as session:
            await self._bind(session, claim, message)
            await self.service().write(
                session,
                message.channel,
                message.chat,
                notice,
                source=message,
                run_id=claim.run,
            )
            await session.execute(
                text(
                    "UPDATE agent_run SET payload=payload || jsonb_build_object('command','done') WHERE id=:run",
                ),
                {'run': claim.run},
            )

    async def reject_input(
        self,
        claim: RunClaim,
        message: InboundMessage,
        notice: Notice,
        *,
        terminal: bool = True,
    ) -> None:
        """Record the input failure with its delivery before the worker settles."""
        if notice.code not in {
            'voice_unreadable',
            'media_unreadable',
            'input_too_large',
            'input_unsupported',
        }:
            raise ValueError('Expected an input failure')
        async with self.database().transaction() as session:
            await self._bind(session, claim, message)
            event = await self.service().write(
                session,
                message.channel,
                message.chat,
                notice,
                source=message,
                run_id=claim.run,
            )
            if not terminal:
                await session.execute(
                    text(
                        "UPDATE turn_input SET message=message - 'attachments' WHERE run_id=:run AND update_id=:update",
                    ),
                    {'run': claim.run, 'update': int(message.event)},
                )
                return
            stored = await session.scalar(
                text(
                    "UPDATE agent_run SET output=jsonb_build_object('telegram_failure_event', CAST(:event AS text)) "
                    "WHERE id=:run AND (output IS NULL OR output='null'::jsonb) AND EXISTS (SELECT 1 FROM turn_input "
                    'WHERE run_id=:run AND channel=:channel AND update_id=:update) RETURNING id',
                ),
                {
                    'event': str(event),
                    'run': claim.run,
                    'channel': message.bot_channel or message.channel,
                    'update': int(message.event),
                },
            )
            if stored is None:
                raise ValueError('No matching unfinished input')

    def worker(self, channel: str, number: int = 1) -> DeliveryWorker:
        name = f'{channel}#{number}'
        if name not in self.workers:
            self.workers[name] = DeliveryWorker(
                self.database(),
                self.guid,
                channel,
                self.send,
            )
        return self.workers[name]

    async def start(self) -> None:
        try:
            channels = self.config().section(CHANNELS).root
        except ConfigError:
            return
        for channel, config in channels.items():
            if isinstance(config, TelegramChannelConfig):
                # NOTE: two, so that one slow chat does not hold up the others
                for number in (1, 2):
                    worker = self.worker(channel, number)
                    self.tasks.append(asyncio.create_task(worker.run()))

    async def dispose(self) -> None:
        for worker in self.workers.values():
            worker.stop()
        if self.tasks:
            timeout = (
                max(
                    (worker.send_timeout_s for worker in self.workers.values()),
                    default=0,
                )
                + _SHUTDOWN_MARGIN
            )
            _, pending = await asyncio.wait(self.tasks, timeout=timeout)
            for task in pending:
                task.cancel()
            await asyncio.gather(*self.tasks, return_exceptions=True)
        await asyncio.gather(*(worker.drain() for worker in self.workers.values()))

    async def send(self, delivery: Delivery) -> str | None:
        channels = self.config().section(CHANNELS).root
        sending_channel = delivery.channel
        configured = channels.get(delivery.channel)
        if not isinstance(configured, TelegramChannelConfig):
            raise DeliveryError('ChannelUnavailable')
        async with _before_telegram(), self.database().session() as session:
            repository = DeliveryRepository(session, self.guid)
            peers = shared_channels(channels, delivery.external_chat_id)
            dynamic = (
                configured.group_owner is not None
                and delivery.external_chat_id.startswith('-')
            )
            if dynamic:
                roster = await TelegramRooms(self.database()).roster(
                    delivery.external_chat_id,
                    '',
                )
                peers = {
                    name: bot
                    for name in roster
                    if isinstance(bot := channels.get(name), TelegramChannelConfig)
                    and bot.group_owner is not None
                }
                if delivery.channel not in peers:
                    raise DeliveryError('ChannelUnavailable')
            if delivery.channel in peers:
                event = await repository.root(delivery.event_id)
                metadata = (
                    event.body.get('delivery') if isinstance(event.body, dict) else None
                )
                sender = (
                    metadata.get('bot_channel') if isinstance(metadata, dict) else None
                )
                if isinstance(sender, str):
                    if sender not in peers:
                        raise DeliveryError('ChannelUnavailable')
                    sending_channel = sender
                elif event.agent:
                    if dynamic and not any(
                        bot.agent == event.agent for bot in peers.values()
                    ):
                        raise DeliveryError('ChannelUnavailable')
                    sending_channel = next(
                        (
                            name
                            for name, bot in peers.items()
                            if bot.agent == event.agent
                        ),
                        delivery.channel,
                    )
                configured = peers[sending_channel]
            payload = await repository.prepare(
                delivery,
                run_status=self.run_status,
            )
        if delivery.channel in peers:
            payload = prepare_group_payload(delivery.channel, sending_channel, payload)
        artifact = None
        if delivery.plan.operation == 'artifact':
            blob_id = payload.get('blob')
            if not isinstance(blob_id, str):
                raise DeliveryError('BlobMissing')
            async with _before_telegram():
                blob = await self.blobs().load(UUID(blob_id))
            if blob is None or blob.data is None:
                raise DeliveryError('BlobMissing')
            artifact = ReplyArtifact.model_validate(
                {
                    'blob': blob_id,
                    'kind': blob.kind,
                    'mime': blob.mime,
                    'size': blob.size,
                    'name': payload.get('name'),
                    'data': blob.data,
                },
            )
            payload = {
                key: value
                for key, value in payload.items()
                if key not in ('blob', 'kind', 'mime', 'size', 'name')
            }
        external = await self.transport.send(
            configured.token,
            delivery.plan.operation,
            payload,
            delivery.plan.timeout_s,
            artifact,
        )

        if external is None:
            return None
        return group_message_id(delivery.channel, sending_channel, external)

    async def receipt(self, channel: str, event: UUID) -> SentMessage | None:
        try:
            return await asyncio.wait_for(
                self._receipt(channel, event),
                timeout=_RECEIPT_WAIT_LIMIT,
            )
        except TimeoutError as error:
            raise MessageDeliveryUncertainError(
                'Delivery receipt is still pending',
            ) from error

    async def _receipt(self, channel: str, event: UUID) -> SentMessage | None:
        async with self.database().session() as session:
            repository = DeliveryRepository(session, self.guid)
            rows = await repository.for_event(event)
            queue = await repository.receipt_queue(event)
        if not rows:
            return None
        budget = self._receipt_budget(queue or rows)
        delay = 0.1
        try:
            async with asyncio.timeout(budget) as deadline:
                receipt_key = f'delivery:receipt:{event}'
                while True:
                    with SIGNALS.subscribe(receipt_key) as settled:
                        async with self.database().session() as session:
                            rows = await DeliveryRepository(
                                session,
                                self.guid,
                            ).for_event(event)
                        if not rows:
                            return None
                        if all(row.status in ('sent', 'received') for row in rows):
                            external = next(
                                (
                                    row.external_message_id
                                    for row in reversed(rows)
                                    if row.external_message_id
                                ),
                                None,
                            )
                            return (
                                SentMessage(external_id=external) if external else None
                            )
                        if any(row.status == 'failed' for row in rows):
                            if any(row.ambiguous_replays for row in rows):
                                raise MessageDeliveryUncertainError(
                                    'Delivery remains uncertain',
                                )
                            if rows[0].plan.operation not in ('message', 'artifact'):
                                raise MessageMutationUnavailableError(
                                    'Telegram mutation failed',
                                )
                            raise MessageNotSentError('Delivery failed')
                        async with self.database().session() as session:
                            waiting = await DeliveryRepository(
                                session,
                                self.guid,
                            ).receipt_queue(event)
                        if waiting != queue:
                            queue = waiting
                            when = deadline.when()
                            deadline.reschedule(
                                max(
                                    when or 0,
                                    asyncio.get_running_loop().time()
                                    + self._receipt_budget(queue or rows),
                                ),
                            )
                        sleep_task = asyncio.create_task(asyncio.sleep(delay))
                        wake_task = asyncio.create_task(settled.wait())
                        try:
                            done, pending = await asyncio.wait(
                                (sleep_task, wake_task),
                                return_when=asyncio.FIRST_COMPLETED,
                            )
                            for task in pending:
                                task.cancel()
                            await asyncio.gather(*pending, return_exceptions=True)
                            if wake_task in done:
                                delay = 0.1
                            else:
                                delay = min(1.0, delay * 2)
                        except BaseException:
                            sleep_task.cancel()
                            wake_task.cancel()
                            raise
        except TimeoutError as error:
            raise MessageDeliveryUncertainError(
                'Delivery receipt is still pending',
            ) from error

    def _receipt_budget(self, rows: tuple[Delivery, ...]) -> float:
        now = self.clock.now()
        budget = 0.0
        for row in rows:
            wait = (
                max(0.0, (row.next_attempt_at - now).total_seconds())
                if row.next_attempt_at is not None
                else 0.0
            )
            budget = max(budget, wait)
            budget += row.plan.timeout_s
        return budget

    async def run_status(self, run: UUID) -> str | None:
        async with self.database().session() as session:
            service = self.runs()
            return await service.status(session, run) if service else None

    async def legacy_decision(
        self,
        token: SecretStr,
        chat: str,
        external: str,
        label: str,
    ) -> None:
        await self.transport.send(
            token,
            'actions',
            {
                'chat_id': chat,
                'message_id': external,
                'reply_markup': build_telegram_reply_markup(
                    (
                        ActionButton(
                            label=f'✓ {label}',
                            kind='decision',
                            value=DECISION_DONE,
                        ),
                    ),
                ),
            },
            5,
        )

    async def typing(self, channel: str, chat: str, thread_key: str = '') -> None:
        config = self.config().section(CHANNELS).root.get(channel)
        if isinstance(config, TelegramChannelConfig):
            await self.transport.typing(config.token, chat, thread_key)
