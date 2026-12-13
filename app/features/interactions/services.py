import asyncio
from collections.abc import Callable
from datetime import timedelta
from typing import override
from uuid import UUID

from app.contracts.channels import (
    DECISION_DONE,
    ActionButton,
    ChannelError,
    ChannelNotifierContract,
    MessageNotSentError,
    MessageOptions,
)
from app.contracts.runs import RunOrigin, ScheduledTurnContract
from app.core.exceptions import InvalidRequestError
from app.features.conversations.contracts import InteractionAnchorServiceContract
from lib.database import DatabaseContract
from lib.guid import GUIDContract
from lib.observability import Logger
from lib.temporal import ClockContract

from .contracts import InteractionServiceContract
from .entities import Interaction, InteractionResponse, InteractionSpec, ResponseInput
from .exceptions import InteractionRefusedError
from .repositories import CHANNEL, InteractionRepository


class InteractionService(InteractionServiceContract):
    def __init__(
        self,
        database: Callable[[], DatabaseContract],
        guid: GUIDContract,
        clock: ClockContract,
        notifier: Callable[[], ChannelNotifierContract | None],
        *,
        logger: Logger,
        anchors: InteractionAnchorServiceContract,
        turns: Callable[[], ScheduledTurnContract | None] = lambda: None,
        inline: Callable[[str], bool] = lambda _: True,
    ) -> None:
        self.anchors = anchors
        self.database = database
        self.guid = guid
        self.clock = clock
        self.notifier = notifier
        self.turns = turns
        self.inline = inline
        self.logger = logger

    @override
    async def create(
        self,
        channel: str,
        chat: str,
        spec: InteractionSpec,
    ) -> tuple[Interaction, bool]:
        now = self.clock.now()
        async with self.database().transaction() as session:
            interaction, cancelled = await InteractionRepository(
                session,
                self.guid,
                self.anchors,
            ).create(
                channel,
                chat,
                spec,
                now,
                now + timedelta(seconds=spec.expires_in_s),
            )
        for previous in cancelled:
            await self.lock(previous, 'Cancelled')
        notifier = self.notifier()
        if notifier is None:
            return interaction, False
        actions = (
            tuple(
                ActionButton(
                    label=choice.label,
                    kind='decision',
                    value=f'i:{interaction.id.hex}:{index}',
                )
                for index, choice in enumerate(interaction.choices)
            )
            + interaction.links
        )
        inline = self.inline(channel)
        text = spec.prompt if inline else self.numbered(interaction)
        try:
            sent = await notifier.notify(
                channel,
                chat,
                text,
                options=MessageOptions(
                    actions=actions if inline else (),
                    urgency=spec.urgency,
                ),
            )
        except ChannelError, MessageNotSentError:
            return interaction, False
        if sent is None:
            return interaction, False
        async with self.database().transaction() as session:
            interaction = await InteractionRepository(
                session,
                self.guid,
                self.anchors,
            ).delivered(
                interaction.id,
                sent.external_id,
            )
        return interaction, True

    @override
    async def get(self, identifier: UUID, wait: float = 0) -> Interaction:
        if not 0 <= wait <= 30:
            raise InvalidRequestError('wait must be between 0 and 30 seconds')
        if not wait:
            return await self._get(identifier)
        deadline = asyncio.get_running_loop().time() + wait
        async with self.database().listen(CHANNEL) as listener:
            while True:
                interaction = await self._get(identifier)
                remaining = deadline - asyncio.get_running_loop().time()
                if interaction.status != 'pending' or remaining <= 0:
                    return interaction
                await listener.wait(min(remaining, 5))

    async def _get(self, identifier: UUID) -> Interaction:
        async with self.database().session() as session:
            return await InteractionRepository(session, self.guid, self.anchors).get(
                identifier,
            )

    @override
    async def by_anchor(self, anchor: UUID) -> Interaction:
        async with self.database().session() as session:
            anchors = await self.anchors.find(session, anchor=anchor)
        if not anchors:
            from .exceptions import InteractionNotFoundError

            raise InteractionNotFoundError('interaction not found')
        return await self.get(anchors[0].interaction_id)

    @override
    async def pending(self, channel: str, chat: str) -> tuple[Interaction, ...]:
        async with self.database().session() as session:
            return await InteractionRepository(
                session,
                self.guid,
                self.anchors,
            ).pending(
                channel,
                chat,
            )

    @override
    async def resolve(
        self,
        identifier: UUID,
        account: UUID | None,
        answer: ResponseInput,
        *,
        channel: str,
        chat: str,
        via: str = 'api',
    ) -> Interaction:
        interaction = await self._get(identifier)
        self.check_target(interaction, channel, chat)
        if account is None:
            raise InteractionRefusedError('link your account first')
        if interaction.account_id is not None and interaction.account_id != account:
            raise InteractionRefusedError('not yours')
        if answer.index is not None:
            if answer.index >= len(interaction.choices):
                raise InvalidRequestError('choice index is out of range')
            response = InteractionResponse.model_validate(
                {
                    'index': answer.index,
                    'value': interaction.choices[answer.index].value,
                    'via': via,
                },
            )
        else:
            if interaction.kind != 'ask_user' or not interaction.free_text:
                raise InvalidRequestError('this interaction accepts choices only')
            response = InteractionResponse.model_validate(
                {'text': answer.text, 'via': via},
            )
        async with self.database().transaction() as session:
            resolved = await InteractionRepository(
                session,
                self.guid,
                self.anchors,
            ).resolve(
                identifier,
                account,
                response,
                self.clock.now(),
            )
        label = (
            interaction.choices[answer.index].label
            if answer.index is not None
            else answer.text or ''
        )
        await self.lock(resolved, f'✓ {label}')
        return resolved

    @staticmethod
    def check_target(interaction: Interaction, channel: str, chat: str) -> None:
        if (interaction.channel, interaction.chat) != (channel, chat):
            raise InteractionRefusedError('not yours')

    @override
    async def consume(self, interaction: Interaction) -> Interaction:
        if interaction.agent is None:
            return interaction
        async with self.database().transaction() as session:
            return await InteractionRepository(
                session,
                self.guid,
                self.anchors,
            ).consume(
                interaction.id,
                self.clock.now(),
            )

    @override
    async def continue_turn(
        self,
        interaction: Interaction,
        origin: RunOrigin | None,
    ) -> Interaction:
        if interaction.agent is None:
            return interaction
        turns = self.turns()
        if turns is None or not turns.enabled() or not turns.accepts(interaction.agent):
            raise InvalidRequestError('continuation agent is unavailable')
        agent = interaction.agent
        interaction = await self.consume(interaction)
        await turns.run(
            agent,
            interaction.channel,
            interaction.chat,
            interaction.answer_text(),
            origin,
        )
        return interaction

    @override
    async def cancel(self, channel: str, chat: str) -> None:
        async with self.database().transaction() as session:
            cancelled = await InteractionRepository(
                session,
                self.guid,
                self.anchors,
            ).cancel(
                channel,
                chat,
                self.clock.now(),
            )
        for interaction in cancelled:
            await self.lock(interaction, 'Cancelled')

    @override
    async def sweep(self) -> None:
        async with self.database().transaction() as session:
            expired = await InteractionRepository(
                session,
                self.guid,
                self.anchors,
            ).expire(
                self.clock.now(),
            )
        for interaction in expired:
            await self.lock(interaction, '⌛ Expired')

    @override
    async def lock(self, interaction: Interaction, label: str) -> None:
        notifier = self.notifier()
        message = interaction.external_message_id
        if notifier is None or message is None or message.startswith('interaction:'):
            return
        try:
            await notifier.set_actions(
                interaction.channel,
                interaction.chat,
                message,
                (
                    ActionButton(label=label, kind='decision', value=DECISION_DONE),
                    *interaction.links,
                ),
            )
        except Exception:
            self.logger.warning(
                'Could not lock interaction %s',
                interaction.id,
                exc_info=True,
            )
