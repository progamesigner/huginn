import asyncio
from collections.abc import Callable
from datetime import timedelta
from typing import Literal, override
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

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
from app.features.agents.contracts import TranscriptServiceContract
from app.features.agents.entities import SelectionPolicy, TurnPrompt
from app.features.conversations.contracts import InteractionAnchorServiceContract
from app.features.conversations.entities import PUSHED_AGENT
from app.features.identities.contracts import IdentityResolutionServiceContract
from lib.database import DatabaseContract
from lib.decision import DecisionContract
from lib.guid import GUIDContract
from lib.observability import Logger
from lib.temporal import ClockContract

from .answers import matching_response
from .contracts import InteractionServiceContract
from .entities import (
    ActionProposal,
    Interaction,
    InteractionResponse,
    InteractionSpec,
    ResponseInput,
)
from .exceptions import InteractionNotFoundError, InteractionRefusedError
from .repositories import CHANNEL, InteractionRepository

_lock_deadline = asyncio.timeout
_LOCK_TIMEOUT = 5
# NOTE: longer than the chat lock wait plus a turn, so queued presses keep their own turn
_RETRY_AFTER = timedelta(minutes=5)
# NOTE: past this an answer whose turn keeps failing stays resolved instead of looping
_RETRY_WINDOW = timedelta(minutes=15)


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
        decisions: Callable[[], DecisionContract | None] = lambda: None,
        turns: Callable[[], ScheduledTurnContract | None] = lambda: None,
        inline: Callable[[str], bool] = lambda _: True,
        identities: Callable[[], IdentityResolutionServiceContract | None] = lambda: (
            None
        ),
        transcripts: Callable[[], TranscriptServiceContract | None] = lambda: None,
    ) -> None:
        self.transcripts = transcripts
        self.identities = identities
        self.decisions = decisions
        self.anchors = anchors
        self.database = database
        self.guid = guid
        self.clock = clock
        self.notifier = notifier
        self.turns = turns
        self.inline = inline
        self.logger = logger
        self._tasks = set[asyncio.Task[None]]()
        self._unstarted = dict[UUID, Interaction]()

    @override
    async def create(
        self,
        channel: str,
        chat: str,
        spec: InteractionSpec | ActionProposal,
        *,
        delivery: MessageOptions | None = None,
    ) -> tuple[Interaction, bool]:
        notifier = self.notifier()
        inline = notifier is not None and self.inline(channel)
        if not inline and (
            isinstance(spec, ActionProposal) or spec.worker_attempt is not None
        ):
            raise MessageNotSentError('worker input requires inline buttons')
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
        if notifier is None or not inline:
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
        options = delivery or MessageOptions(urgency=spec.urgency)
        actions += tuple(action for action in options.actions if action.kind == 'copy')
        options = options.model_copy(update={'actions': actions})
        try:
            sent = await notifier.notify(
                channel,
                chat,
                spec.prompt,
                options=options,
            )
            if sent is None:
                raise MessageNotSentError('channel returned no message receipt')
        except ChannelError, MessageNotSentError:
            async with self.database().transaction() as session:
                await InteractionRepository(
                    session,
                    self.guid,
                    self.anchors,
                ).cancel_one(
                    interaction.id,
                    self.clock.now(),
                    delivery_failed=spec.worker_attempt is not None,
                )
            raise
        async with self.database().transaction() as session:
            interaction = await InteractionRepository(
                session,
                self.guid,
                self.anchors,
            ).delivered(
                interaction.id,
                sent.external_id,
            )
        if interaction.response is not None:
            response = interaction.response
            label = (
                interaction.choices[response.index].label
                if response.index is not None
                else response.text or ''
            )
            await self.lock(interaction, f'✓ {label}')
        elif interaction.status in {'cancelled', 'expired'}:
            await self.lock(
                interaction,
                '⌛ Expired' if interaction.status == 'expired' else 'Cancelled',
            )
        return interaction, True

    @override
    async def edit_message(
        self,
        identifier: UUID,
        text: str,
        options: MessageOptions,
        closed_label: str | None = None,
    ) -> None:
        notifier = self.notifier()
        if notifier is None:
            raise MessageNotSentError('channel is unavailable')
        async with self.database().transaction() as session:
            interaction = await InteractionRepository(
                session,
                self.guid,
                self.anchors,
            ).amend_prompt(identifier, text, self.clock.now())
            if (
                interaction.status == 'pending'
                and interaction.expires_at > self.clock.now()
            ):
                actions = tuple(
                    ActionButton(
                        label=choice.label,
                        kind='decision',
                        value=f'i:{interaction.id.hex}:{index}',
                    )
                    for index, choice in enumerate(interaction.choices)
                )
            else:
                label = closed_label or 'Cancelled'
                if interaction.response is not None:
                    response = interaction.response
                    answer = (
                        interaction.choices[response.index].label
                        if response.index is not None
                        else response.text or ''
                    )
                    label = f'✓ {answer}'
                elif interaction.status == 'expired' or (
                    interaction.status == 'pending'
                    and interaction.expires_at <= self.clock.now()
                ):
                    label = '⌛ Expired'
                actions = (
                    ActionButton(label=label, kind='decision', value=DECISION_DONE),
                )
            options = options.model_copy(
                update={
                    'actions': actions
                    + tuple(
                        action
                        for action in options.actions
                        if action.kind != 'decision'
                    ),
                },
            )
            await notifier.edit(
                interaction.channel,
                interaction.chat,
                interaction.external_message_id or '',
                text,
                options,
            )

    @override
    async def replace_message(
        self,
        channel: str,
        chat: str,
        message: str,
        previous: UUID | None,
        spec: InteractionSpec | None,
        text: str,
        options: MessageOptions,
    ) -> Interaction | None:
        notifier = self.notifier()
        if notifier is None:
            raise MessageNotSentError('channel is unavailable')
        cancelled = ()
        async with self.database().transaction() as session:
            repository = InteractionRepository(session, self.guid, self.anchors)
            if previous is not None:
                await repository.get(previous, for_update=True)
                await repository.cancel_one(previous, self.clock.now())
            interaction = None
            if spec is not None:
                now = self.clock.now()
                interaction, cancelled = await repository.create(
                    channel,
                    chat,
                    spec,
                    now,
                    now + timedelta(seconds=spec.expires_in_s),
                )
                actions = tuple(
                    ActionButton(
                        label=choice.label,
                        kind='decision',
                        value=f'i:{interaction.id.hex}:{index}',
                    )
                    for index, choice in enumerate(interaction.choices)
                ) + tuple(
                    action for action in options.actions if action.kind != 'decision'
                )
                options = options.model_copy(update={'actions': actions})
            await notifier.edit(channel, chat, message, text, options)
            if previous is not None:
                # Keep stale answers from changing a message after its actions were replaced.
                await self.anchors.detach(
                    session,
                    previous,
                    preserve_reply=spec is None,
                )
            if interaction is not None:
                interaction = await repository.delivered(interaction.id, message)
        for item in cancelled:
            if item.id != previous:
                await self.lock(item, 'Cancelled')
        return interaction

    @override
    async def worker_input(
        self,
        session: AsyncSession,
        run: UUID,
        attempt: int,
        *,
        action: Literal['read', 'cancel', 'consume'] = 'read',
    ) -> Interaction | None:
        repository = InteractionRepository(session, self.guid, self.anchors)
        item = await repository.worker_input(run, attempt)
        if item is not None:
            if action == 'cancel':
                await repository.cancel_one(item.id, self.clock.now())
            elif (
                action == 'consume'
                and item.kind == 'ask_user'
                and item.status == 'resolved'
            ):
                await repository.consume(item.id, self.clock.now())
        return item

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
        if interaction.kind == 'propose_action' and (
            via != 'button' or interaction.account_id is None
        ):
            raise InteractionRefusedError(
                'use the assigned account and approval buttons',
            )
        if via == 'api' and interaction.agent is not None:
            turns = self.turns()
            if turns is None or not turns.accepts(interaction.agent):
                raise InvalidRequestError('continuation agent is unavailable')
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
        await self._remember(resolved, account)
        return resolved

    async def _remember(self, interaction: Interaction, account: UUID) -> None:
        # NOTE: agent, chat-turn and run answers already reach a turn of their own
        if (
            interaction.agent is not None
            or interaction.chat_turn
            or interaction.agent_run_id is not None
            or interaction.kind == 'propose_action'
            or (transcripts := self.transcripts()) is None
        ):
            return
        prompt = TurnPrompt(text=interaction.answer_text(), actor=f'user:{account}')
        try:
            await transcripts.record(
                interaction.channel,
                interaction.chat,
                PUSHED_AGENT,
                (prompt,),
                '',
            )
        except Exception:
            self.logger.warning('Could not record an interaction answer', exc_info=True)

    @staticmethod
    def check_target(interaction: Interaction, channel: str, chat: str) -> None:
        if (interaction.channel, interaction.chat) != (channel, chat):
            raise InteractionRefusedError('not yours')

    @override
    async def match(
        self,
        channel: str,
        chat: str,
        account: UUID | None,
        text: str,
        reply_to: str | None,
        selection: SelectionPolicy | None,
    ) -> Interaction | None:
        if account is None:
            return None
        pending = tuple(
            interaction
            for interaction in await self.pending(channel, chat)
            if interaction.kind != 'propose_action'
            and interaction.expires_at > self.clock.now()
            and interaction.account_id in (None, account)
        )
        replied = tuple(
            interaction
            for interaction in pending
            if reply_to is not None and interaction.external_message_id == reply_to
        )
        candidates = replied or pending
        matched = None
        for interaction in candidates:
            response = await matching_response(interaction, text, reply_to, None, None)
            if response is not None:
                matched = interaction, response
                break
        if (
            matched is None
            and candidates
            and selection is not None
            and selection.engine == 'decision'
        ):
            response = await matching_response(
                candidates[0],
                text,
                reply_to,
                selection,
                self.decisions(),
                logger=self.logger,
            )
            if response is not None:
                matched = candidates[0], response
        if matched is None:
            return None
        interaction, (answer, via) = matched
        try:
            return await self.resolve(
                interaction.id,
                account,
                answer,
                channel=channel,
                chat=chat,
                via=via,
            )
        except InteractionRefusedError:
            return None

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
        if turns is None or not turns.accepts(interaction.agent):
            raise InvalidRequestError('continuation agent is unavailable')
        agent = interaction.agent
        interaction = await self.consume(interaction)
        self._unstarted[interaction.id] = interaction
        task = asyncio.create_task(
            self._continue_turn(turns, agent, interaction, origin),
        )
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return interaction

    async def _continue_turn(
        self,
        turns: ScheduledTurnContract,
        agent: str,
        interaction: Interaction,
        origin: RunOrigin | None,
    ) -> None:
        self._unstarted.pop(interaction.id, None)
        ran = False
        try:
            ran = await turns.run(
                agent,
                interaction.channel,
                interaction.chat,
                interaction.answer_text(),
                origin,
            )
        except Exception:
            self.logger.exception(
                'Interaction continuation failed for %s',
                interaction.id,
            )
        finally:
            if not ran:
                await asyncio.shield(self._restore(interaction))

    async def _restore(self, interaction: Interaction) -> None:
        async with self.database().transaction() as session:
            await InteractionRepository(session, self.guid, self.anchors).restore(
                interaction,
                self.clock.now(),
            )

    async def _origin(self, interaction: Interaction) -> RunOrigin | None:
        account = interaction.resolved_by_account_id
        if account is None or interaction.agent is None:
            return None
        origin = RunOrigin(
            agent=interaction.agent,
            actor=f'user:{account}',
            channel=interaction.channel,
            chat=interaction.chat,
            account=str(account),
        )
        identities = self.identities()
        user = await identities.find_by_id(account) if identities is not None else None
        if user is None:
            return origin
        return origin.model_copy(
            update={
                'handle': user.handle,
                'display_name': user.display_name,
                'memory_scope': user.memory_scope,
                'bindings': user.bindings,
            },
        )

    async def dispose(self) -> None:
        tasks = tuple(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
        for interaction in tuple(self._unstarted.values()):
            await self._restore(interaction)
        self._unstarted.clear()

    @override
    async def cancel_one(self, identifier: UUID) -> None:
        async with self.database().transaction() as session:
            await InteractionRepository(session, self.guid, self.anchors).cancel_one(
                identifier,
                self.clock.now(),
            )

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
        async with self.database().session() as session:
            retryable = await InteractionRepository(
                session,
                self.guid,
                self.anchors,
            ).retryable(
                self.clock.now() - _RETRY_WINDOW,
                self.clock.now() - _RETRY_AFTER,
            )
        for interaction in retryable:
            try:
                await self.continue_turn(interaction, await self._origin(interaction))
            except InteractionRefusedError:
                continue
            except Exception:
                self.logger.exception('Could not retry interaction %s', interaction.id)

    @override
    async def lock(self, interaction: Interaction, label: str) -> None:
        notifier = self.notifier()
        message = interaction.external_message_id
        if notifier is None or message is None or message.startswith('interaction:'):
            return
        try:
            async with (
                _lock_deadline(_LOCK_TIMEOUT),
                self.database().transaction() as session,
            ):
                current = await InteractionRepository(
                    session,
                    self.guid,
                    self.anchors,
                ).get(interaction.id, for_update=True)
                if current.external_message_id != message:
                    return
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
            # If a slow replacement rolls back after this timeout, old buttons can remain visible.
            self.logger.warning(
                'Could not lock interaction %s',
                interaction.id,
                exc_info=True,
            )
