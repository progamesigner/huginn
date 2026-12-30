import json
from collections.abc import Callable, Mapping
from uuid import UUID, uuid5

from app.contracts.channels import (
    ATTACHMENT_LIMITS,
    ChannelGatewayContract,
    ChannelReplyContract,
    InboundAttachment,
    InboundCommand,
    InboundMessage,
    StoredAttachment,
)
from app.contracts.notices import Notice
from app.contracts.runs import ANCHOR, RunClaim, RunControlContract
from app.contracts.tasks import WorkControlContract
from app.features.agents.contracts import (
    RunGuidance,
    ScopedCommandsServiceContract,
    TurnServiceContract,
    current_guidance,
)
from app.features.agents.entities import (
    PromptAttachment,
    RoutingPolicy,
    TurnPrompt,
    TurnRequest,
)
from app.features.channels.config import ChannelConfig, routing_policy
from app.features.channels.contracts import TranscriptionServiceContract
from app.features.channels.documents import attachment_hint, read_document
from app.features.channels.exceptions import TranscriptionUnavailableError
from app.features.channels.registry import CommandHelp, CommandRegistry
from app.features.conversations.contracts import ConversationAnchorServiceContract
from app.features.conversations.entities import ConversationAnchor
from app.features.identities.contracts import IdentityResolutionServiceContract
from app.features.identities.entities import (
    AnonymousPrincipal,
    LinkedPrincipal,
    Principal,
)
from app.features.interactions.contracts import InteractionServiceContract
from app.features.notices.providers import render_help
from lib.documents import SUPPORTED_MIMES
from lib.guid import parse_guid
from lib.observability import Logger

from .config import TelegramChannelConfig, shared_channels
from .gateways import BufferedReply, OutboxGateway
from .menus import TelegramMenuService
from .rooms import group_message_id

type GatewayFactory = Callable[[TelegramChannelConfig], ChannelGatewayContract]

_UNATTRIBUTED = ''
_UNHEARD = Notice(code='voice_unreadable')
_UNREADABLE = Notice(code='media_unreadable')
_TOO_LARGE = Notice(code='input_too_large')
_UNSUPPORTED = Notice(code='input_unsupported')
_NOT_A_RUN = Notice(code='command.invalid_run_id')


def addresses_all(message: InboundMessage) -> bool:
    return (
        not message.attachments
        and message.reply_to is None
        and message.command is None
        and message.callback_query_id is None
        and message.text.lower().split(maxsplit=1)[:1] == ['@all']
    )


def _decline_note(messages: tuple[InboundMessage, ...]) -> Notice:
    attachments = tuple(
        attachment for message in messages for attachment in message.attachments
    )
    if any(
        attachment.size is not None
        and attachment.size > ATTACHMENT_LIMITS[attachment.kind]
        for attachment in attachments
    ):
        return _TOO_LARGE
    if any(
        attachment.kind == 'document' and attachment.mime not in SUPPORTED_MIMES
        for attachment in attachments
    ):
        return _UNSUPPORTED
    audible = any(attachment.kind == 'audio' for attachment in attachments)

    return _UNHEARD if audible else _UNREADABLE


def _prompt(
    text: str,
    attachments: tuple[PromptAttachment, ...],
    principal: Principal | None,
) -> TurnPrompt:
    if isinstance(principal, LinkedPrincipal):
        return TurnPrompt(
            text=text,
            actor=principal.stable_key,
            attachments=attachments,
            account=str(principal.user_id),
            handle=principal.handle,
            display_name=principal.display_name,
            memory_scope=principal.memory_scope,
            bindings=principal.bindings,
            exclusive_bindings=principal.exclusive_bindings,
        )

    actor = _UNATTRIBUTED if principal is None else principal.stable_key
    return TurnPrompt(text=text, actor=actor, attachments=attachments)


class TelegramTurnProcessor:
    logger: Logger
    commands: CommandRegistry
    gateway: GatewayFactory
    identities: IdentityResolutionServiceContract
    transcription: TranscriptionServiceContract
    turns: TurnServiceContract

    def __init__(
        self,
        turns: TurnServiceContract,
        identities: IdentityResolutionServiceContract,
        gateway: GatewayFactory,
        transcription: TranscriptionServiceContract,
        commands: CommandRegistry,
        *,
        logger: Logger,
        channels: Callable[[], Mapping[str, ChannelConfig]] = dict,
        min_rounds: Callable[[], int] = lambda: 1,
        scoped_commands: ScopedCommandsServiceContract | None = None,
        menus: TelegramMenuService | None = None,
        anchors: Callable[[], ConversationAnchorServiceContract | None] = lambda: None,
        runs: Callable[[], RunControlContract | None] = lambda: None,
        work: Callable[[], WorkControlContract | None] = lambda: None,
        interactions: Callable[[], InteractionServiceContract | None] = lambda: None,
    ) -> None:
        self.channels = channels
        self.min_rounds = min_rounds
        self.interactions = interactions
        self.runs = runs
        self.work = work
        self.scoped_commands = scoped_commands
        self.menus = menus
        self.anchors = anchors
        self.logger = logger.bind(component='telegram')
        self.commands = commands
        self.gateway = gateway
        self.identities = identities
        self.transcription = transcription
        self.turns = turns

    async def process(
        self,
        channel: TelegramChannelConfig,
        messages: tuple[InboundMessage, ...],
        *,
        claim: RunClaim | None = None,
        events: dict[str, UUID] | None = None,
    ) -> None:
        if not messages:
            return

        if claim is None and len(messages) > 1:
            separate = any(message.interaction_id is not None for message in messages)
            if not separate and (interactions := self.interactions()) is not None:
                try:
                    separate = bool(
                        await interactions.pending(
                            messages[-1].channel,
                            messages[-1].chat,
                            messages[-1].thread_key,
                        ),
                    )
                except Exception:
                    self.logger.warning(
                        'Could not check pending interactions',
                        exc_info=True,
                    )
            if separate:
                for message in messages:
                    await self.process(channel, (message,))
                return

        gateway = self.gateway(channel)
        # One identity lookup per sender serves command checks and the turn.
        actors = dict[str, Principal | None]()
        scoped = set[int]()
        for index, message in enumerate(messages):
            if (command := message.command) is not None:
                if await self._scoped(channel, command, message, actors):
                    scoped.add(index)
                else:
                    await self._command(gateway, command, message, channel, claim=claim)
            if self.menus is not None:
                self.menus.schedule(channel, message)

        said = tuple(
            message
            for index, message in enumerate(messages)
            if message.command is None or index in scoped
        )
        if not said:
            return

        reply = gateway.reply(said[-1])
        try:
            await reply.start()
            if claim is not None:
                await reply.on_run(claim.run)
            unreadable = list[InboundMessage]()
            request = await self._request(
                channel,
                gateway,
                said,
                actors,
                events=events,
                unreadable=unreadable,
            )
            if claim is not None:
                request = request.model_copy(
                    update={
                        'claim': claim,
                        'input_events': tuple((events or {}).values()),
                    },
                )
            if not request.prompts:
                if any(message.text for message in said):
                    await reply.finish()
                    return
                if claim is not None and isinstance(reply, BufferedReply):
                    await reply.outbox.reject_input(
                        claim,
                        said[-1],
                        _decline_note(said),
                    )
                    raise ValueError('Unreadable input')
                await self._decline(reply, said)
                return

            if claim is not None and isinstance(reply, BufferedReply):
                for failed in unreadable:
                    await reply.outbox.reject_input(
                        claim,
                        failed,
                        _decline_note((failed,)),
                        terminal=False,
                    )
            await self.turns.handle(request, reply)
        except Exception:
            if claim is not None:
                raise
            self.logger.exception('Turn failed for chat %s', said[-1].chat)
            await self._abandon(gateway, reply, said)
        finally:
            await reply.close()

    async def control(
        self,
        channel: TelegramChannelConfig,
        message: InboundMessage,
    ) -> bool:
        """Stop or steer the topic's work at once, ahead of the turn that waits on them."""
        if message.command is not None and message.command.name == 'cancel':
            work = self.work()
            if work is None:
                return False
            args = message.command.args.strip()
            run = parse_guid(args) if args else None
            # NOTE: a mistyped id must not stop every run of the topic
            if args and run is None:
                await self._say(channel, message, _NOT_A_RUN)
                return True
            principal = await self._actor(channel, message)
            await work.stop(
                message,
                principal.user_id if isinstance(principal, LinkedPrincipal) else None,
                run,
            )
            return True
        runs = self.runs()
        if (
            runs is None
            or message.command is not None
            or message.addressed
            or message.attachments
            or message.reply_to is None
            or not message.text
        ):
            return False
        anchor = await self._anchor(message.channel, message.chat, message.reply_to)
        if anchor is None or anchor.kind != ANCHOR:
            return False
        run = anchor.context.get('run')
        if not isinstance(run, str):
            return False
        principal = await self._actor(channel, message)
        account = principal.user_id if isinstance(principal, LinkedPrincipal) else None
        if await runs.steer(
            message.channel,
            message.chat,
            UUID(run),
            message.text,
            account,
            steer_id=uuid5(UUID(run), f'{message.channel}:{message.event}'),
        ):
            await self._say(channel, message, Notice(code='command.steered'))
            return True
        # NOTE: without a task to carry on, or with files, the reply is an ordinary message
        if (
            account is None
            or message.attachments
            or not await runs.follow_up(
                message.channel,
                message.chat,
                UUID(run),
                message.text,
                account=account,
                message_id=message.id,
            )
        ):
            return False
        await self._say(channel, message, Notice(code='command.continued'))
        return True

    async def _say(
        self,
        channel: TelegramChannelConfig,
        message: InboundMessage,
        text: str | Notice,
    ) -> None:
        reply = self.gateway(channel).reply(message)
        if isinstance(text, Notice):
            if isinstance(reply, BufferedReply):
                await reply.emit(text)
            else:
                await reply.on_notice(text)
        else:
            await reply.on_text(text)
        await reply.finish()

    async def _scoped(
        self,
        channel: TelegramChannelConfig,
        command: InboundCommand,
        message: InboundMessage,
        actors: dict[str, Principal | None],
    ) -> bool:
        # Only a personal command the sender can use enters the turn pipeline;
        # anything else keeps the built-in unknown-command answer.
        if (
            message.bot_channel is not None
            or self.scoped_commands is None
            or command.name in self.commands.names()
            or not self.scoped_commands.enabled(routing_policy(channel))
        ):
            return False
        try:
            key = message.user or _UNATTRIBUTED
            if key not in actors:
                actors[key] = await self._actor(channel, message)
            request = TurnRequest(
                channel=message.channel,
                chat=message.chat,
                thread_key=message.thread_key,
                policy=routing_policy(channel),
                prompts=(_prompt('', (), actors[key]),),
            )
            listing = await self.scoped_commands.inventory(request)
        except Exception:
            # Let the turn pipeline report the failure on this message.
            self.logger.warning(
                'Could not list personal commands for /%s',
                command.name,
                exc_info=True,
            )
            return True
        return any(item.name == command.name for item in listing)

    async def _abandon(
        self,
        gateway: ChannelGatewayContract,
        reply: ChannelReplyContract,
        messages: tuple[InboundMessage, ...],
    ) -> None:
        try:
            await reply.abandon()
        except Exception:
            self.logger.exception('Could not finish the partial reply')

        interactions = self.interactions()
        for message in messages:
            try:
                # NOTE: first, or the sweep would still run what the person sends again
                if message.interaction_id is not None and interactions is not None:
                    await interactions.give_up(message.interaction_id)
                await gateway.abandon(message)
            except Exception:
                self.logger.exception(
                    'Could not report failure for message %s',
                    message.id,
                )

    async def _actor(
        self,
        channel: TelegramChannelConfig,
        message: InboundMessage,
    ) -> Principal | None:
        if message.user is None:
            return None

        if message.bot_channel is not None:
            return AnonymousPrincipal(
                provider=message.kind,
                realm=message.channel,
                external_user_id=message.user,
            )
        principal = await self.identities.resolve(
            message.kind,
            message.channel,
            message.user,
        )
        if isinstance(principal, LinkedPrincipal) and message.language_code:
            await self.identities.observe_language(
                message.kind,
                message.channel,
                message.user,
                message.language_code,
            )
        return principal

    async def _attachments(
        self,
        gateway: ChannelGatewayContract,
        message: InboundMessage,
    ) -> tuple[PromptAttachment, ...]:
        carried = []
        for attachment in message.attachments:
            if isinstance(attachment, StoredAttachment):
                data = b''
                if attachment.kind != 'audio':
                    if attachment.blob is None or not isinstance(
                        gateway,
                        OutboxGateway,
                    ):
                        raise LookupError('Missing stored media')
                    blob = await gateway.outbox.blobs().load(attachment.blob)
                    if blob is None or blob.data is None:
                        raise LookupError('Stored media expired')
                    data = blob.data
                carried.append(
                    PromptAttachment(
                        kind=attachment.kind,
                        mime=attachment.mime,
                        reference=attachment.reference,
                        unique=attachment.unique,
                        data=data,
                        hint=attachment_hint(attachment),
                        name=attachment.name,
                        transcript=attachment.transcript,
                    ),
                )
                continue
            if attachment.kind == 'document' and attachment.mime not in SUPPORTED_MIMES:
                continue
            if (
                attachment.size is not None
                and attachment.size > ATTACHMENT_LIMITS[attachment.kind]
            ):
                continue
            try:
                data = await gateway.fetch(attachment)
            except Exception:
                self.logger.exception(
                    'Could not fetch the %s of message %s',
                    attachment.kind,
                    message.id,
                )
                continue

            if (carrying := await self._carry(attachment, data, message)) is not None:
                carried.append(carrying)

        return tuple(carried)

    async def _carry(
        self,
        attachment: InboundAttachment,
        data: bytes,
        message: InboundMessage,
    ) -> PromptAttachment | None:
        transcript = None
        document_text = None
        if attachment.kind == 'audio':
            transcript = await self._transcript(attachment, data, message)
            if not transcript or not transcript.strip():
                return None
        elif attachment.kind == 'document':
            reading = await read_document(
                attachment.mime,
                data,
                attachment.name,
                attachment_hint(attachment),
                logger=self.logger,
            )
            transcript = reading.transcript
            document_text = reading.text

        return PromptAttachment(
            kind=attachment.kind,
            mime=attachment.mime,
            reference=attachment.reference,
            unique=attachment.unique,
            data=data,
            hint=attachment_hint(attachment),
            name=attachment.name,
            transcript=transcript,
            document_text=document_text,
        )

    async def _command(
        self,
        gateway: ChannelGatewayContract,
        command: InboundCommand,
        message: InboundMessage,
        channel: TelegramChannelConfig | None = None,
        *,
        claim: RunClaim | None = None,
    ) -> None:
        self.logger.info('Handling /%s for chat %s', command.name, message.chat)
        reply = gateway.reply(message)
        durable = claim is not None and command.name in ('new', 'compact')
        if durable and isinstance(reply, BufferedReply):
            await reply.outbox.start_command(claim)
        try:
            if (
                command.name == 'help'
                and message.bot_channel is None
                and self.scoped_commands is not None
                and channel is not None
            ):
                principal = await self._actor(channel, message)
                request = TurnRequest(
                    channel=message.channel,
                    chat=message.chat,
                    thread_key=message.thread_key,
                    policy=routing_policy(channel),
                    prompts=(_prompt('', (), principal),),
                )
                listing = await self.scoped_commands.inventory(request)
                answer = CommandHelp(
                    builtins=tuple(
                        item.name
                        for item in self.commands.listing()
                        if item.description_code
                    ),
                    scoped=tuple(
                        (item.name, item.description)
                        for item in self.commands.listing()
                        if not item.description_code
                    )
                    + tuple((item.name, item.description) for item in listing),
                    hint=True,
                )
            else:
                source = (
                    message.model_copy(update={'user': None})
                    if message.bot_channel
                    else message
                )
                answer = await self.commands.dispatch(command, source)
        except Exception:
            if claim is not None:
                raise
            self.logger.exception(
                'Command /%s failed for chat %s',
                command.name,
                message.chat,
            )
            await self._abandon(gateway, gateway.reply(message), (message,))
            return

        if (
            claim is not None
            and isinstance(reply, BufferedReply)
            and isinstance(answer, Notice)
        ):
            await reply.outbox.finish_command(claim, message, answer)
            return
        if isinstance(answer, CommandHelp):
            if isinstance(reply, BufferedReply):
                await reply.emit(
                    Notice(code='command.help_heading'),
                    help_menu=answer.metadata(),
                )
            else:
                await reply.on_text(
                    render_help(answer.builtins, answer.scoped, 'en', hint=answer.hint),
                )
        elif isinstance(answer, Notice):
            if isinstance(reply, BufferedReply):
                await reply.emit(answer)
            else:
                await reply.on_notice(answer)
        else:
            await reply.on_text(answer)
        await reply.finish()

    async def _decline(
        self,
        reply: ChannelReplyContract,
        messages: tuple[InboundMessage, ...],
    ) -> None:
        self.logger.info('Nothing readable in the round for chat %s', messages[-1].chat)
        notice = _decline_note(messages)
        if isinstance(reply, BufferedReply):
            await reply.emit(notice)
        else:
            await reply.on_notice(notice)
        await reply.finish()

    async def _transcript(
        self,
        attachment: InboundAttachment,
        data: bytes,
        message: InboundMessage,
    ) -> str | None:
        try:
            return await self.transcription.transcribe(attachment.mime, data)
        except TranscriptionUnavailableError:
            self.logger.warning(
                'Dropping the voice of message %s: no transcription is configured',
                message.id,
            )
        except Exception:
            self.logger.exception(
                'Could not transcribe the voice of message %s',
                message.id,
            )

        return None

    async def _anchor(
        self,
        channel: str,
        chat: str,
        external_message_id: str,
    ) -> ConversationAnchor | None:
        try:
            service = self.anchors()
            if service is None:
                return None
            return await service.lookup(channel, chat, external_message_id)
        except Exception:
            self.logger.warning(
                'Anchor lookup failed for %s:%s:%s',
                channel,
                chat,
                external_message_id,
                exc_info=True,
            )
            return None

    async def _request(
        self,
        channel: TelegramChannelConfig,
        gateway: ChannelGatewayContract,
        messages: tuple[InboundMessage, ...],
        actors: dict[str, Principal | None] | None = None,
        *,
        events: dict[str, UUID] | None = None,
        unreadable: list[InboundMessage] | None = None,
    ) -> TurnRequest:
        actors = {} if actors is None else actors
        prompts = []
        routed_agent = None
        answered_interaction = False
        denied = set[str]()
        participants = set[str]()
        for message in messages:
            attachments = await self._attachments(gateway, message)
            if unreadable is not None and message.attachments and not attachments:
                unreadable.append(message)
            if not message.text and not attachments:
                continue

            key = message.user or _UNATTRIBUTED
            if key not in actors:
                actors[key] = await self._actor(channel, message)
            body = message.text
            if message.command is not None:
                body = (
                    '/'
                    + message.command.name
                    + (' ' + message.command.args if message.command.args else '')
                )
            interaction = None
            answer_id = None
            answered_by_card = False
            interactions = self.interactions()
            if (
                interactions is not None
                and message.command is None
                and (
                    message.interaction_id is not None
                    or not events
                    or message.event not in events
                )
            ):
                if message.interaction_id is not None:
                    interaction = await interactions.get(message.interaction_id)
                    principal = actors[key]
                    if interaction.resolved_by_account_id is not None and (
                        not isinstance(principal, LinkedPrincipal)
                        or principal.user_id != interaction.resolved_by_account_id
                    ):
                        raise ValueError('Card answerer is no longer linked')
                else:
                    principal = actors[key]
                    account = (
                        principal.user_id
                        if isinstance(principal, LinkedPrincipal)
                        else None
                    )
                    try:
                        interaction = await interactions.match(
                            message.channel,
                            message.chat,
                            account,
                            body,
                            message.reply_to,
                            routing_policy(channel).selection,
                            message.thread_key,
                            inbound=(
                                message,
                                channel.agent
                                or (channel.router.fallback if channel.router else '')
                                or '',
                            ),
                        )
                    except Exception:
                        if isinstance(current_guidance(), RunGuidance):
                            raise
                        self.logger.warning(
                            'Could not match an interaction answer',
                            exc_info=True,
                        )
                if (
                    interaction is not None
                    and interaction.status != 'resolved'
                    and not (
                        interaction.status == 'consumed'
                        and events
                        and message.event in events
                    )
                ):
                    continue
                if interaction is not None:
                    denied.update(interaction.denied_tools)
                    participants.update(interaction.participants)
                if interaction is not None and interaction.agent is None:
                    # NOTE: GET readers already see the answer; only pushed ones reach the chat
                    if not interaction.chat_turn:
                        continue
                    answer_id = interaction.id
                    if message.interaction_id is not None:
                        body = interaction.answer_text()
                        answered_by_card = True
                    interaction = None
                if interaction is not None:
                    answer_id = interaction.id
                    body = interaction.answer_text()
                    answered_by_card = True
                    routed_agent = interaction.agent
                    answered_interaction = True
            if interaction is None and message.reply_to is not None:
                anchor = await self._anchor(
                    message.channel,
                    message.chat,
                    message.reply_to,
                )
                if anchor is not None:
                    if (
                        anchor.agent is not None
                        and not answered_interaction
                        and not message.addressed
                    ):
                        routed_agent = anchor.agent
                    if message.reply_text:
                        body = f'[Replied message: {message.reply_text}]\n{body}'
                    if anchor.context:
                        serialized = json.dumps(anchor.context, ensure_ascii=False)
                        body = f'[Replied anchor ({anchor.kind}): {serialized}]\n{body}'
                elif message.reply_text:
                    body = f'[Replied message: {message.reply_text}]\n{body}'
            aliases = tuple[str, ...]()
            if (
                message.supergroup
                and message.bot_channel
                and message.reply_to
                and not message.reply_bot
            ):
                # A member's message may have been accepted by another bot in the same supergroup.
                number = message.reply_to.rpartition(':')[2]
                receivers = message.room_channels or tuple(
                    shared_channels(self.channels(), message.chat),
                )
                aliases = tuple(
                    group_message_id(message.channel, name, number)
                    for name in receivers
                )
            prompts.append(
                _prompt(body, attachments, actors[key]).model_copy(
                    update={
                        # NOTE: a press names the card's message, which Huginn sent
                        'message_id': None
                        if message.callback_query_id is not None
                        else message.id,
                        'language_code': message.language_code,
                        'update_id': int(message.event) if events is not None else None,
                        'event_id': events.get(message.event)
                        if events is not None
                        else None,
                        'interaction_id': answer_id,
                        'reply_to': message.reply_to,
                        'reply_aliases': aliases,
                        'origin': 'interaction' if answered_by_card else 'user',
                    },
                ),
            )

        base_policy = routing_policy(channel)
        policy = (
            RoutingPolicy(agent=routed_agent)
            if routed_agent is not None
            and (
                answered_interaction
                or not base_policy.allowed
                or routed_agent in base_policy.allowed
                or routed_agent == base_policy.agent
            )
            else base_policy
        )
        discussion = tuple[str, ...]()
        broadcast = addresses_all(messages[-1])
        room = messages[-1].room_channels
        automatic = (bool(room) and channel.discussion_rounds is not None) or any(
            str(group) == messages[-1].chat for group in channel.discussion_groups
        )
        if (broadcast or automatic) and all(
            not message.private
            and message.bot_channel == message.channel
            and not message.addressed
            and message.interaction_id is None
            and message.reply_to is None
            and not message.attachments
            and not message.text.lstrip().startswith('/')
            for message in messages
        ):
            channels = self.channels()
            peers = (
                {
                    name: bot
                    for name in room
                    if isinstance(bot := channels.get(name), TelegramChannelConfig)
                    and bot.group_owner is not None
                }
                if room
                else shared_channels(channels, messages[-1].chat)
            )
            if room and len(peers) != len(room):
                raise ValueError('Group channel unavailable')
            discussion = tuple(
                peer.agent for peer in peers.values() if peer.agent is not None
            )
            policy = RoutingPolicy(agent=discussion[0], allowed=frozenset(discussion))
        return TurnRequest(
            public_group=messages[-1].bot_channel is not None,
            discussion=discussion,
            discussion_rounds=(channel.discussion_rounds or self.min_rounds())
            if discussion and not broadcast
            else 1,
            discussion_summary=not (discussion and broadcast),
            channel=messages[-1].channel,
            chat=messages[-1].chat,
            thread_key=messages[-1].thread_key,
            policy=policy,
            prompts=tuple(prompts),
            denied_tools=frozenset(denied),
            participants=tuple(sorted(participants)),
            group=any(not message.private for message in messages),
        )
