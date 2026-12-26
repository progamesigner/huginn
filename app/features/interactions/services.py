import asyncio
from collections.abc import Awaitable, Callable, Sequence
from datetime import timedelta
from typing import Literal, override
from uuid import UUID

from pydantic import JsonValue
from sqlalchemy.ext.asyncio import AsyncSession

from app.contracts.channels import (
    DECISION_DONE,
    ActionButton,
    ChannelError,
    ChannelNotifierContract,
    MessageDeliveryUncertainError,
    MessageMutationUnavailableError,
    MessageNotSentError,
    MessageOptions,
)
from app.contracts.runs import RunOrigin, ScheduledTurnContract
from app.contracts.tasks import TaskLifecycleContract
from app.core.exceptions import InvalidRequestError
from app.core.streaming import SIGNALS
from app.features.agents.contracts import RunGuidance, current_guidance
from app.features.agents.entities import SelectionPolicy
from app.features.conversations.contracts import InteractionAnchorServiceContract
from app.features.conversations.providers import (
    DeliveryRepository,
    EventDraft,
    EventRepository,
    OutboxService,
    bind_conversation,
    check_claim,
)
from app.features.identities.contracts import IdentityResolutionServiceContract
from app.features.notices.providers import render_label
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
    TaskReview,
)
from .exceptions import (
    CommittedInteractionMutationError,
    InteractionNotFoundError,
    InteractionRefusedError,
)
from .repositories import CHANNEL, InteractionRepository

_lock_deadline = asyncio.timeout
_LOCK_TIMEOUT = 5
# NOTE: longer than the chat lock wait plus a turn, so queued presses keep their own turn
_RETRY_AFTER = timedelta(minutes=5)
# NOTE: past this no sweep continues an answer; an unspent approval is given up
_RETRY_WINDOW = timedelta(minutes=15)
_SWEEP_MARGIN = timedelta(minutes=1)


class InteractionService(InteractionServiceContract):
    _listener_task: asyncio.Task[None] | None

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
        tasks: Callable[[], TaskLifecycleContract] | None = None,
    ) -> None:
        self.tasks = tasks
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
        self._listener_task = None
        self._listener_ready = asyncio.Event()
        self._waiters = 0

    async def _run_listener(self) -> None:
        try:
            async with self.database().listen(CHANNEL) as listener:
                self._listener_ready.set()
                while self._waiters > 0:
                    await listener.wait(5)
                    SIGNALS.notify(f'interaction:{CHANNEL}')
        except asyncio.CancelledError:
            raise
        except Exception:
            self.logger.debug('Shared interaction listener stopped', exc_info=True)
        finally:
            self._listener_ready.clear()
            self._listener_task = None
            SIGNALS.notify(f'interaction:{CHANNEL}')

    @property
    @override
    def durable(self) -> bool:
        notifier = self.notifier()
        return notifier is not None and notifier.durable is True

    @override
    async def create(
        self,
        channel: str,
        chat: str,
        spec: InteractionSpec | ActionProposal | TaskReview,
        *,
        delivery: MessageOptions | None = None,
        acceptance: Callable[[AsyncSession], Awaitable[Interaction | None]]
        | None = None,
        thread_key: str = '',
    ) -> tuple[Interaction, bool]:
        notifier = self.notifier()
        inline = notifier is not None and self.inline(channel)
        if not inline and (
            isinstance(spec, ActionProposal) or spec.worker_attempt is not None
        ):
            raise MessageNotSentError('worker input requires inline buttons')
        now = self.clock.now()
        async with self.database().transaction() as session:
            if (
                acceptance is not None
                and (existing := await acceptance(session)) is not None
            ):
                return existing, True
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
                delivery=delivery,
                thread_key=thread_key,
            )
        if acceptance is not None and notifier is not None and notifier.durable is True:
            return interaction, True
        for previous in cancelled:
            await self.lock(previous, '', label_code='label.cancelled')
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
                event_id=await self._card_event(interaction),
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
            await self.lock(
                interaction,
                f'✓ {label}',
                label_code=('label.approve' if response.index == 0 else 'label.reject')
                if interaction.verdict and response.index is not None
                else None,
                chosen=True,
            )
        elif interaction.status in {'cancelled', 'expired'}:
            await self.lock(
                interaction,
                '',
                label_code='label.expired'
                if interaction.status == 'expired'
                else 'label.cancelled',
            )
        return interaction, True

    @override
    async def edit_message(
        self,
        identifier: UUID,
        text: str,
        options: MessageOptions,
        closed_label: str | None = None,
        *,
        closed_label_code: str | None = None,
    ) -> None:
        notifier = self.notifier()
        if notifier is None:
            raise MessageNotSentError('channel is unavailable')
        async with self.database().transaction() as session:
            current = await InteractionRepository(session, self.guid, self.anchors).get(
                identifier,
            )
            await self._bind(session, current)
            interaction = await InteractionRepository(
                session,
                self.guid,
                self.anchors,
            ).amend_prompt(identifier, text, self.clock.now())
            labels = dict[str, JsonValue]()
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
                label = closed_label or ''
                if closed_label is None:
                    labels = dict[str, JsonValue](
                        {'0': {'code': closed_label_code or 'label.cancelled'}},
                    )
                if interaction.response is not None:
                    response = interaction.response
                    answer = (
                        interaction.choices[response.index].label
                        if response.index is not None
                        else response.text or ''
                    )
                    label = f'✓ {answer}'
                    labels = (
                        dict[str, JsonValue](
                            {
                                '0': {
                                    'code': 'label.approve'
                                    if response.index == 0
                                    else 'label.reject',
                                    'chosen': True,
                                },
                            },
                        )
                        if interaction.verdict and response.index is not None
                        else {}
                    )
                elif interaction.status == 'expired' or (
                    interaction.status == 'pending'
                    and interaction.expires_at <= self.clock.now()
                ):
                    label = ''
                    labels = dict[str, JsonValue]({'0': {'code': 'label.expired'}})
                actions = (
                    ActionButton(label=label, kind='decision', value=DECISION_DONE),
                )
            if interaction.status == 'pending' and interaction.verdict:
                labels = dict[str, JsonValue](
                    {'0': {'code': 'label.approve'}, '1': {'code': 'label.reject'}},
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
            event_id = await self._revise(
                session,
                interaction,
                text=text,
                options=options,
                action_labels=labels or None,
            )
        if labels:
            fallback_actions = list(options.actions)
            for index, action in enumerate(fallback_actions):
                spec = labels.get(str(index))
                if isinstance(spec, dict) and isinstance(spec.get('code'), str):
                    fallback_actions[index] = action.model_copy(
                        update={
                            'label': render_label(
                                str(spec['code']),
                                'en',
                                chosen=spec.get('chosen') is True,
                            ),
                        },
                    )
            options = options.model_copy(update={'actions': tuple(fallback_actions)})
        if event_id is not None:
            await notifier.edit(
                interaction.channel,
                interaction.chat,
                interaction.external_message_id or '',
                text,
                options,
                event_id=event_id,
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
            now = self.clock.now()
            chat_id = await self.anchors.prepare(session, channel, chat)
            if previous is not None:
                current = await repository.get(previous)
                self.check_target(current, channel, chat)
                if current.conversation_id is not None:
                    await bind_conversation(
                        session,
                        self.guid,
                        chat_id,
                        now,
                        conversation_id=current.conversation_id,
                    )
            if spec is not None:
                await bind_conversation(
                    session,
                    self.guid,
                    chat_id,
                    now,
                    parent_run_id=spec.run_claim.run if spec.run_claim else None,
                )
            target = await OutboxService(self.database(), self.guid, self.clock).target(
                session,
                channel,
                chat,
                message,
            )
            active = await DeliveryRepository(session, self.guid).controller(
                target,
            )
            if (
                active is not None
                and active.interaction_id is not None
                and active.interaction_id != previous
            ):
                current = await repository.get(active.interaction_id)
                await self._bind(session, current)
                await repository.cancel_one(current.id, self.clock.now())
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
                    delivery=options,
                    target=(
                        await DeliveryRepository(session, self.guid).root(
                            target,
                        )
                    ).id,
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
            event_id = await OutboxService(
                self.database(),
                self.guid,
                self.clock,
            ).revise(
                session,
                target,
                text=text,
                options=options,
                controller_set=True,
                interaction=interaction.id if interaction else None,
            )
            if previous is not None:
                # Keep stale answers from changing a message after its actions were replaced.
                await self.anchors.detach(
                    session,
                    previous,
                    preserve_reply=spec is None,
                )
            if interaction is not None and not message.startswith('event:'):
                interaction = await repository.delivered(interaction.id, message)
        try:
            await notifier.edit(
                channel,
                chat,
                message,
                text,
                options,
                event_id=event_id,
            )
        except (
            MessageMutationUnavailableError,
            MessageDeliveryUncertainError,
            TimeoutError,
        ) as error:
            raise CommittedInteractionMutationError(
                str(error),
                interaction,
                pending=not isinstance(error, MessageMutationUnavailableError),
            ) from error
        for item in cancelled:
            if item.id != previous:
                await self.lock(item, '', label_code='label.cancelled')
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
        self._waiters += 1
        if self._listener_task is None or self._listener_task.done():
            self._listener_ready.clear()
            self._listener_task = asyncio.create_task(self._run_listener())
        try:
            try:
                await asyncio.wait_for(
                    self._listener_ready.wait(),
                    timeout=min(wait, 2),
                )
            except TimeoutError:
                pass
            signal_key = f'interaction:{CHANNEL}'
            while True:
                with SIGNALS.subscribe(signal_key) as woke:
                    interaction = await self._get(identifier)
                    remaining = deadline - asyncio.get_running_loop().time()
                    if interaction.status != 'pending' or remaining <= 0:
                        return interaction
                    try:
                        await asyncio.wait_for(woke.wait(), timeout=min(remaining, 1.0))
                    except TimeoutError:
                        pass
        finally:
            self._waiters -= 1
            if self._waiters <= 0:
                self._stop_listener()

    def _stop_listener(self) -> None:
        task = self._listener_task
        if task is not None:
            task.cancel()
            self._listener_task = None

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
    async def pending(
        self,
        channel: str,
        chat: str,
        thread_key: str = '',
    ) -> tuple[Interaction, ...]:
        async with self.database().session() as session:
            return await InteractionRepository(
                session,
                self.guid,
                self.anchors,
            ).pending(
                channel,
                chat,
                thread_key,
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
        result, replayed = await self.resolve_once(
            identifier,
            account,
            answer,
            channel=channel,
            chat=chat,
            via=via,
        )
        if replayed:
            raise InteractionRefusedError('already answered', reason='already_answered')
        return result

    @override
    async def resolve_once(
        self,
        identifier: UUID,
        account: UUID | None,
        answer: ResponseInput,
        *,
        channel: str,
        chat: str,
        via: str = 'api',
    ) -> tuple[Interaction, bool]:
        interaction = await self._get(identifier)
        self.check_target(interaction, channel, chat)
        if account is None:
            raise InteractionRefusedError(
                'link your account first',
                reason='link_required',
            )
        if interaction.account_id is not None and interaction.account_id != account:
            raise InteractionRefusedError('not yours', reason='not_yours')
        if interaction.kind == 'propose_action' and (
            via != 'button' or interaction.account_id is None
        ):
            raise InteractionRefusedError(
                'use the assigned account and approval buttons',
                reason='approval_button_required',
            )
        if (
            via == 'api'
            and interaction.agent is not None
            and interaction.status == 'pending'
        ):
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
            if (
                interaction.chat_id is not None
                and interaction.conversation_id is not None
            ):
                await bind_conversation(
                    session,
                    self.guid,
                    interaction.chat_id,
                    self.clock.now(),
                    conversation_id=interaction.conversation_id,
                )
            resolved, replayed = await InteractionRepository(
                session,
                self.guid,
                self.anchors,
            ).resolve_once(
                identifier,
                account,
                response,
                self.clock.now(),
            )
            if replayed:
                return resolved, True
            if resolved.task_id is not None and resolved.kind == 'review':
                if self.tasks is None:
                    raise RuntimeError('A review needs the tasks feature')
                await self.tasks().settle(
                    session,
                    resolved.task_id,
                    account,
                    approved=answer.index == 0,
                )
            if resolved.agent is None and not resolved.chat_turn:
                await self._answer_event(session, resolved, account)
        label = (
            interaction.choices[answer.index].label
            if answer.index is not None
            else answer.text or ''
        )
        await self.lock(resolved, f'✓ {label}')
        return resolved, False

    async def _answer_event(
        self,
        session: AsyncSession,
        interaction: Interaction,
        account: UUID,
    ) -> None:
        if interaction.conversation_id is None:
            raise ValueError('Interaction has no conversation binding')
        anchors = await self.anchors.find(session, identifier=interaction.id)
        reply_to = anchors[0].event_id if anchors else None
        await EventRepository(session, self.guid, self.clock).append(
            interaction.conversation_id,
            [
                EventDraft(
                    kind='answer',
                    author='user',
                    account_id=account,
                    interaction_id=interaction.id,
                    agent_run_id=interaction.agent_run_id,
                    reply_to_id=reply_to,
                    body={'text': interaction.answer_text()},
                ),
            ],
        )

    @staticmethod
    def check_target(interaction: Interaction, channel: str, chat: str) -> None:
        if (interaction.channel, interaction.chat) != (channel, chat):
            raise InteractionRefusedError('not yours', reason='not_yours')

    @override
    async def match(
        self,
        channel: str,
        chat: str,
        account: UUID | None,
        text: str,
        reply_to: str | None,
        selection: SelectionPolicy | None,
        thread_key: str = '',
    ) -> Interaction | None:
        if account is None:
            return None
        pending = tuple(
            interaction
            for interaction in await self.pending(channel, chat, thread_key)
            if not interaction.verdict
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
        if interaction.id in self._unstarted:
            raise InteractionRefusedError(
                'continuation is already queued',
                reason='already_queued',
            )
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
        ran = False
        try:
            ran = await turns.run(
                agent,
                interaction.channel,
                interaction.chat,
                interaction.answer_text(),
                (
                    origin
                    or RunOrigin(
                        agent=agent,
                        actor=f'user:{interaction.resolved_by_account_id}',
                        channel=interaction.channel,
                        chat=interaction.chat,
                        account=str(interaction.resolved_by_account_id)
                        if interaction.resolved_by_account_id
                        else None,
                    )
                ).model_copy(
                    update={
                        'conversation_id': interaction.conversation_id,
                        'interaction_id': interaction.id,
                        'thread_key': interaction.thread_key,
                        'denied_tools': tuple(
                            sorted(
                                {
                                    *interaction.denied_tools,
                                    *(origin.denied_tools if origin else ()),
                                },
                            ),
                        ),
                        'participants': tuple(
                            sorted(
                                {
                                    *interaction.participants,
                                    *(origin.participants if origin else ()),
                                },
                            ),
                        ),
                    },
                ),
            )
        except Exception:
            self.logger.exception(
                'Interaction continuation failed for %s',
                interaction.id,
            )
        finally:
            self._unstarted.pop(interaction.id, None)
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
    async def cancel(self, channel: str, chat: str, thread_key: str = '') -> None:
        async with self.database().transaction() as session:
            cancelled = await InteractionRepository(
                session,
                self.guid,
                self.anchors,
            ).cancel(
                channel,
                chat,
                self.clock.now(),
                thread_key,
            )
            if isinstance(guidance := current_guidance(), RunGuidance):
                await check_claim(session, guidance.claim, 'write')
        if not self.durable:
            for interaction in cancelled:
                await self.lock(interaction, '', label_code='label.cancelled')

    @override
    async def retries(self, interaction: UUID) -> bool:
        now = self.clock.now()
        async with self.database().transaction() as session:
            return await InteractionRepository(
                session,
                self.guid,
                self.anchors,
                # NOTE: too close to the end of the window, no sweep may come in time
            ).retries(
                interaction,
                now - (_RETRY_WINDOW - _SWEEP_MARGIN),
                now + _RETRY_AFTER + _SWEEP_MARGIN,
                now,
            )

    @override
    async def give_up(self, interaction: UUID) -> None:
        async with self.database().transaction() as session:
            await InteractionRepository(session, self.guid, self.anchors).give_up(
                interaction,
                self.clock.now(),
            )

    @override
    async def release(self, session: AsyncSession, runs: Sequence[UUID]) -> bool:
        return await InteractionRepository(session, self.guid, self.anchors).release(
            runs,
            self.clock.now(),
        )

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
        if not self.durable:
            for interaction in expired:
                await self.lock(interaction, '', label_code='label.expired')
        await self._lapse()
        async with self.database().session() as session:
            retryable = await InteractionRepository(
                session,
                self.guid,
                self.anchors,
            ).retryable(
                self.clock.now() - _RETRY_WINDOW,
                self.clock.now() - _RETRY_AFTER,
                self.clock.now(),
            )
        for interaction in retryable:
            try:
                await self.continue_turn(interaction, await self._origin(interaction))
            except InteractionRefusedError:
                continue
            except Exception:
                self.logger.exception('Could not retry interaction %s', interaction.id)

    async def _lapse(self) -> None:
        now = self.clock.now()
        try:
            async with self.database().session() as session:
                cards = await InteractionRepository(
                    session,
                    self.guid,
                    self.anchors,
                ).lapsed(now - _RETRY_WINDOW)
        except Exception:
            self.logger.exception('Could not look for answers that no turn took up')
            return
        for card in cards:
            # NOTE: one at a time, so that a card that cannot be closed holds up no other
            try:
                async with self.database().transaction() as session:
                    await InteractionRepository(
                        session,
                        self.guid,
                        self.anchors,
                    ).lapse(card, now - _RETRY_WINDOW, now)
            except Exception:
                self.logger.exception('Could not close interaction %s', card)

    @override
    async def lock(
        self,
        interaction: Interaction,
        label: str,
        *,
        label_code: str | None = None,
        chosen: bool = False,
    ) -> None:
        if label_code:
            label = render_label(label_code, 'en', chosen=chosen)
        notifier = self.notifier()
        if notifier is None:
            return
        try:
            async with _lock_deadline(_LOCK_TIMEOUT):
                async with self.database().transaction() as session:
                    await self._bind(session, interaction)
                    current = await InteractionRepository(
                        session,
                        self.guid,
                        self.anchors,
                    ).get(interaction.id, for_update=True)
                    event_id = await self._revise(
                        session,
                        current,
                        options=MessageOptions(
                            actions=(
                                ActionButton(
                                    label=label,
                                    kind='decision',
                                    value=DECISION_DONE,
                                ),
                                *interaction.links,
                            ),
                        ),
                        actions_only=True,
                        action_labels={'0': {'code': label_code, 'chosen': chosen}}
                        if label_code
                        else {},
                    )
                if (
                    event_id is not None
                    and current.external_message_id
                    and not current.external_message_id.startswith('interaction:')
                ):
                    await notifier.set_actions(
                        current.channel,
                        current.chat,
                        current.external_message_id,
                        (
                            ActionButton(
                                label=label,
                                kind='decision',
                                value=DECISION_DONE,
                            ),
                            *current.links,
                        ),
                        event_id=event_id,
                    )
        except Exception:
            # If a slow replacement rolls back after this timeout, old buttons can remain visible.
            self.logger.warning(
                'Could not lock interaction %s',
                interaction.id,
                exc_info=True,
            )

    async def _bind(self, session: AsyncSession, interaction: Interaction) -> None:
        if interaction.chat_id is not None and interaction.conversation_id is not None:
            await bind_conversation(
                session,
                self.guid,
                interaction.chat_id,
                self.clock.now(),
                conversation_id=interaction.conversation_id,
            )

    async def _card_event(self, interaction: Interaction) -> UUID | None:
        async with self.database().session() as session:
            anchors = await self.anchors.find(session, identifier=interaction.id)
            return anchors[0].event_id if anchors else None

    async def _revise(
        self,
        session: AsyncSession,
        interaction: Interaction,
        *,
        text: str = '',
        options: MessageOptions | None = None,
        actions_only: bool = False,
        action_labels: dict[str, JsonValue] | None = None,
    ) -> UUID | None:
        anchors = await self.anchors.find(session, identifier=interaction.id)
        if not anchors or anchors[0].event_id is None:
            raise LookupError('Card event not found')
        controller = await DeliveryRepository(session, self.guid).controller(
            anchors[0].event_id,
        )
        if controller is None or controller.interaction_id != interaction.id:
            return None
        return await OutboxService(self.database(), self.guid, self.clock).revise(
            session,
            anchors[0].event_id,
            text=text,
            options=options,
            actions_only=actions_only,
            action_labels=action_labels,
        )
