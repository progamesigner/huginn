import asyncio
from collections.abc import Callable
from contextlib import suppress

from app.contracts.channels import InboundMessage
from app.contracts.notices import Notice
from app.contracts.runs import LocalRunsContract, RunControlContract
from app.core.config.exceptions import ConfigError
from app.core.config.registry import HuginnConfig
from app.features.channels.config import CHANNELS
from app.features.interactions.contracts import InteractionServiceContract
from lib.concurrency import TaskSupervisorContract
from lib.observability import Logger

from .actor import TelegramChatActor
from .config import TelegramChannelConfig
from .outbox import TelegramOutbox

SWEEP = 15.0


class TelegramRecovery:
    """Takes care of the messages a Huginn that stopped was still working on."""

    actor: Callable[[], TelegramChatActor]
    logger: Logger
    outbox: TelegramOutbox
    supervisor: TaskSupervisorContract
    task: asyncio.Task[None] | None

    def __init__(
        self,
        config: Callable[[], HuginnConfig],
        actor: Callable[[], TelegramChatActor],
        outbox: TelegramOutbox,
        supervisor: TaskSupervisorContract,
        *,
        logger: Logger,
        local: Callable[[], LocalRunsContract | None],
        runs: Callable[[], RunControlContract | None],
        interactions: Callable[[], InteractionServiceContract | None],
    ) -> None:
        self.config = config
        self.actor = actor
        self.outbox = outbox
        self.supervisor = supervisor
        self.logger = logger.bind(component='telegram')
        self.local = local
        self.runs = runs
        self.interactions = interactions
        self.chats = set[tuple[str, str, str]]()
        self.seen = set[tuple[str, str]]()
        self.task = None

    async def start(self) -> None:
        try:
            channels = self.config().section(CHANNELS).root.values()
        except ConfigError:
            return
        if any(isinstance(channel, TelegramChannelConfig) for channel in channels):
            self.task = asyncio.create_task(self._watch())

    async def dispose(self) -> None:
        if self.task is not None:
            self.task.cancel()
            with suppress(asyncio.CancelledError):
                await self.task
            self.task = None

    async def _watch(self) -> None:
        while True:
            try:
                await self.recover()
            except Exception:
                self.logger.exception('Could not look for interrupted messages')
            await asyncio.sleep(SWEEP)

    async def recover(self) -> None:
        left = dict[tuple[str, str, str], set[str]]()
        before, self.seen = self.seen, set()
        for message in await self.actor().inbox.unfinished():
            self.seen.add((message.channel, message.event))
            # NOTE: one seen for the first time may still be on its way to its chat's lock
            if (message.channel, message.event) in before:
                left.setdefault(
                    (message.channel, message.chat, message.thread_key),
                    set(),
                ).add(message.event)
        for chat, events in left.items():
            if chat not in self.chats:
                self.chats.add(chat)
                self.supervisor.spawn(self._take_up(*chat, frozenset(events)))

    async def _take_up(
        self,
        channel: str,
        chat: str,
        thread_key: str,
        events: frozenset[str],
    ) -> None:
        try:
            await self.actor().take_up(
                channel,
                chat,
                events,
                self._interrupted,
                thread_key=thread_key,
            )
        except Exception:
            self.logger.exception('Could not take up the messages of %s', channel)
        finally:
            self.chats.discard((channel, chat, thread_key))

    async def _interrupted(self, message: InboundMessage) -> None:
        """Ask for the message again, unless its answer is already on its way."""
        progress, answer = 'untouched', message.interaction_id
        unfinished = tuple[str, ...]()
        if (local := self.local()) is not None:
            left = await local.interrupted(
                message.channel,
                message.chat,
                message.id,
                message.interaction_id,
            )
            progress, unfinished = left.progress, left.unfinished
            # NOTE: a typed reply names no question itself; its run does
            answer = answer or left.interaction
            if (runs := self.runs()) is not None:
                for run in left.delegated:
                    await runs.cancel(message.channel, message.chat, run)
        self.logger.warning('A turn was interrupted by a stop: %s', progress)
        interactions = self.interactions()
        if progress == 'answered' or (
            answer is not None
            and interactions is not None
            and await interactions.retries(answer)
        ):
            return
        await self.outbox.service().publish(
            message.channel,
            message.chat,
            Notice(
                code='message_interrupted_midway'
                if progress == 'acted'
                else 'message_interrupted',
                lines=(
                    Notice(
                        code='actions_unknown',
                        params={'tools': ', '.join(unfinished)},
                    ),
                )
                if unfinished
                else (),
            ),
            source=message,
        )
