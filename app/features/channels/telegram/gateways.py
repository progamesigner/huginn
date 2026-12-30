import asyncio
from collections.abc import Awaitable, Callable, Sequence
from contextlib import suppress
from typing import override
from uuid import UUID

from pydantic import JsonValue

from app.contracts.channels import (
    DECISION_DONE,
    ActionButton,
    ChannelGatewayContract,
    ChannelMenuContract,
    ChannelReplyContract,
    DeliveredMessage,
    InboundAttachment,
    InboundMessage,
    MessageOptions,
    ReplyArtifact,
    ToolPhase,
    TurnEnding,
)
from app.contracts.notices import Notice
from app.features.conversations.providers import failure_diagnostic
from lib.observability import create_logger

from .outbox import TelegramOutbox
from .rooms import bot_message_number

logger = create_logger(__name__)


class BufferedReply(ChannelReplyContract):
    typing: asyncio.Task[None] | None
    run: UUID | None

    def __init__(self, outbox: TelegramOutbox, message: InboundMessage) -> None:
        self.outbox = outbox
        self.message = message
        self.text = ''
        self.agent = None
        self.events = tuple[UUID, ...]()
        self.artifacts = list[ReplyArtifact]()
        self.typing = None
        self.external = tuple[str, ...]()
        self.finished = False
        self.run = None

    @override
    def messages(self) -> tuple[str, ...]:
        return self.external

    @override
    async def bind_events(self, events: tuple[UUID, ...]) -> bool:
        self.events += events
        return True

    @override
    async def bind_delivery(
        self,
        callback: Callable[[Sequence[DeliveredMessage]], Awaitable[None]],
    ) -> None:
        pass

    @override
    async def start(self) -> None:
        pass

    @override
    async def abandon(self) -> None:
        await self.finish()

    @override
    async def finish(self) -> None:
        await self.close()
        if self.finished:
            return
        self.finished = True
        try:
            if not self.events:
                if self.text:
                    self.events = (
                        await self.outbox.service().publish(
                            self.message.channel,
                            self.message.chat,
                            self.text,
                            source=self.message,
                            agent=self.agent,
                        ),
                    )
                for artifact in self.artifacts:
                    self.events += (
                        await self.outbox.service().publish(
                            self.message.channel,
                            self.message.chat,
                            '',
                            source=self.message,
                            artifact=artifact,
                        ),
                    )
        except Exception as error:
            if not self.events:
                raise
            logger.exception(
                'Additional reply output could not be queued',
                exc_info=(RuntimeError, RuntimeError(type(error).__name__), None),
                **failure_diagnostic(error),
            )
        logger.info('Queued the reply')
        logger.info('Finished the reply')

    @override
    async def close(self) -> None:
        if self.typing is not None:
            self.typing.cancel()
            with suppress(asyncio.CancelledError):
                await self.typing
            self.typing = None

    @override
    async def on_artifact(self, artifact: ReplyArtifact) -> None:
        self.artifacts.append(artifact)

    @override
    async def on_routed(self, agent: str) -> None:
        self.agent = agent
        if self.typing is None:
            self.typing = asyncio.create_task(self._typing())
            await asyncio.sleep(0)

    async def _typing(self) -> None:
        while True:
            try:
                state = (
                    await self.outbox.run_status(self.run)
                    if self.run is not None
                    else 'running'
                )
                if state in (None, 'succeeded', 'failed', 'cancelled'):
                    return
                if state == 'running':
                    await self.outbox.typing(
                        self.message.bot_channel or self.message.channel,
                        self.message.chat,
                        self.message.thread_key,
                    )
            except Exception as error:
                logger.exception(
                    'Typing notification failed',
                    exc_info=(RuntimeError, RuntimeError(type(error).__name__), None),
                    **failure_diagnostic(error),
                )
            await asyncio.sleep(4)

    @override
    async def on_run(self, run: UUID) -> None:
        self.run = run

    async def emit(
        self,
        notice: Notice,
        *,
        help_menu: dict[str, JsonValue] | None = None,
    ) -> None:
        self.events += (
            await self.outbox.service().publish(
                self.message.channel,
                self.message.chat,
                notice,
                source=self.message,
                help_menu=help_menu,
            ),
        )

    @override
    async def on_notice(self, notice: Notice) -> None:
        pass

    @override
    async def on_text(self, fragment: str) -> None:
        self.text += fragment

    @override
    async def on_tool(self, name: str, phase: ToolPhase) -> None:
        pass

    @override
    async def unfinished(self, ending: TurnEnding) -> None:
        await self.close()


class OutboxGateway(ChannelGatewayContract, ChannelMenuContract):
    def __init__(
        self,
        gateway: ChannelGatewayContract,
        outbox: TelegramOutbox,
        *,
        legacy_decision: Callable[[str, str, str], Awaitable[None]] | None = None,
    ) -> None:
        self.legacy_decision = legacy_decision
        self.gateway = gateway
        self.outbox = outbox

    @override
    async def answer_callback(
        self,
        callback_query_id: str,
        text: str | None = None,
        show_alert: bool = False,
    ) -> None:
        await self.gateway.answer_callback(callback_query_id, text, show_alert)

    @override
    async def abandon(self, message: InboundMessage) -> None:
        await self.outbox.service().publish(
            message.channel,
            message.chat,
            Notice(code='message_processing_failed'),
            source=message,
        )

    @override
    async def acknowledge(self, message: InboundMessage) -> None:
        if message.callback_query_id is not None:
            try:
                await self.gateway.answer_callback(message.callback_query_id)
            finally:
                if (
                    message.command is None
                    and message.reply_to is not None
                    and message.interaction_id is None
                ):
                    try:
                        await self.outbox.service().mutate(
                            message.channel,
                            message.chat,
                            message.reply_to,
                            'revision',
                            actions_only=True,
                            options=MessageOptions(
                                actions=(
                                    ActionButton(
                                        label=f'✓ {message.decision_label or message.text}',
                                        kind='decision',
                                        value=DECISION_DONE,
                                    ),
                                ),
                            ),
                        )
                    except LookupError:
                        number = bot_message_number(
                            message.channel,
                            message.bot_channel or message.channel,
                            message.reply_to,
                        )
                        if self.legacy_decision is not None and number is not None:
                            try:
                                await self.legacy_decision(
                                    message.chat,
                                    number,
                                    message.decision_label or message.text,
                                )
                            except Exception:
                                logger.warning(
                                    'Could not mark the legacy decision',
                                    exc_info=True,
                                )
                    except Exception as error:
                        logger.warning(
                            'Could not queue the decision marker',
                            exc_info=(
                                RuntimeError,
                                RuntimeError(type(error).__name__),
                                None,
                            ),
                            **failure_diagnostic(error),
                        )

    @override
    async def fetch(self, attachment: InboundAttachment) -> bytes:
        return await self.gateway.fetch(attachment)

    @override
    def reply(self, message: InboundMessage) -> ChannelReplyContract:
        return BufferedReply(self.outbox, message)

    @override
    async def set_commands(
        self,
        chat: str,
        member: str | None,
        commands: tuple[tuple[str, str], ...],
        language: str = '',
    ) -> None:
        if isinstance(self.gateway, ChannelMenuContract):
            await self.gateway.set_commands(chat, member, commands, language)

    @override
    async def delete_commands(
        self,
        chat: str,
        member: str | None,
        language: str = '',
    ) -> None:
        if isinstance(self.gateway, ChannelMenuContract):
            await self.gateway.delete_commands(chat, member, language)
