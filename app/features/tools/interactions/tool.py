import json
from typing import Annotated, Literal, override
from uuid import UUID

from pydantic import BaseModel, Field, field_validator

from app.contracts.channels import (
    ActionButton,
    ChannelError,
    ChannelNotifierContract,
    ContentBlock,
    MessageDeliveryUncertainError,
    MessageNotSentError,
    MessageOptions,
    MessageUrgency,
)
from app.core.exceptions import AppError
from app.features.agents.contracts import ToolParams, TypedTool
from app.features.agents.entities import TurnScope
from app.features.interactions.contracts import InteractionServiceContract
from app.features.interactions.entities import Choice, InteractionSpec
from app.features.tools.config import ToolConfig
from app.features.tools.exceptions import ToolError

SENT_INSTRUCTION = (
    'The person sees this content. Do not repeat or summarize it in the final reply. '
    'End the turn without more text unless you have something new. '
    'An answer arrives as a new message.'
)


class ReplyAction(ActionButton):
    kind: Literal['link', 'copy']


class ReplySegmentToolConfig(ToolConfig):
    kind: Annotated[Literal['reply_segment'], Field()]


class ReactToolConfig(ToolConfig):
    kind: Annotated[Literal['react'], Field()]


class ReplySegmentParams(ToolParams):
    text: Annotated[str, Field(min_length=1, max_length=8000)]
    urgency: Annotated[MessageUrgency, Field()] = 'normal'
    sensitive: Annotated[bool, Field()] = False
    blocks: Annotated[tuple[ContentBlock, ...], Field()] = ()
    actions: Annotated[
        tuple[ReplyAction, ...],
        Field(
            description='Link or copy buttons only; use present_options for decisions.',
        ),
    ] = ()
    reply_to: Annotated[str | None, Field()] = None

    @field_validator('actions', mode='before')
    @classmethod
    def no_decisions(cls, value: object) -> object:
        if isinstance(value, (list, tuple)) and any(
            (isinstance(action, dict) and action.get('kind') == 'decision')
            or (isinstance(action, ActionButton) and action.kind == 'decision')
            for action in value
        ):
            raise ValueError('use present_options for decision buttons')
        return value


class ReactParams(ToolParams):
    emoji: Annotated[str, Field(min_length=1, max_length=16)]
    message_id: Annotated[str | None, Field(min_length=1)] = None


class ReplySegmentTool(TypedTool[ReplySegmentParams]):
    name = 'reply_segment'
    params = ReplySegmentParams
    description = (
        'Send an immediate message segment to the current chat with optional '
        'semantic blocks (collapsible, callout, code, diff, kv_list, table, spoiler) '
        'and action buttons (link, copy). Use present_options for decisions.'
    )

    def __init__(
        self,
        notifier: ChannelNotifierContract,
        turn: TurnScope,
    ) -> None:
        self.notifier = notifier
        self.turn = turn

    @override
    async def run(self, params: ReplySegmentParams) -> str:
        options = MessageOptions(
            urgency=params.urgency,
            sensitive=params.sensitive,
            blocks=params.blocks,
            actions=params.actions,
            reply_to=params.reply_to,
        )
        try:
            sent = await self.notifier.notify(
                self.turn.channel,
                self.turn.chat,
                params.text,
                options=options,
            )
            return json.dumps(
                {
                    'sent': True,
                    'instruction': SENT_INSTRUCTION,
                    'external_message_id': None if sent is None else sent.external_id,
                },
            )
        except AppError as error:
            return f'Could not send reply segment: {error.message}'


class ReactTool(TypedTool[ReactParams]):
    name = 'react'
    params = ReactParams
    description = (
        'React to the latest incoming message with an emoji. Omit message_id for '
        'this message. Only supply a known message_id to target another message '
        'in the same chat. Never guess an ID.'
    )

    def __init__(
        self,
        notifier: ChannelNotifierContract,
        turn: TurnScope,
    ) -> None:
        self.notifier = notifier
        self.turn = turn

    @override
    async def run(self, params: ReactParams) -> str:
        message_id = params.message_id or self.turn.message_id
        if message_id is None:
            return 'Could not add reaction: no incoming message. Provide a message_id.'
        try:
            await self.notifier.react(
                self.turn.channel,
                self.turn.chat,
                message_id,
                params.emoji,
            )
            return 'reacted'
        except AppError as error:
            return f'Could not add reaction: {error.message}'


def build_reply_segment(
    notifier: ChannelNotifierContract,
    config: BaseModel,
    scope: TurnScope,
) -> ReplySegmentTool:
    if not isinstance(config, ReplySegmentToolConfig):
        raise ToolError(
            f'reply_segment requires ReplySegmentToolConfig, got {type(config).__name__}',
        )
    return ReplySegmentTool(notifier, scope)


def build_react(
    notifier: ChannelNotifierContract,
    config: BaseModel,
    scope: TurnScope,
) -> ReactTool:
    if not isinstance(config, ReactToolConfig):
        raise ToolError(
            f'react requires ReactToolConfig, got {type(config).__name__}',
        )
    return ReactTool(notifier, scope)


class PresentOptionsToolConfig(ToolConfig):
    kind: Annotated[Literal['present_options'], Field()]


class AskUserToolConfig(ToolConfig):
    kind: Annotated[Literal['ask_user'], Field()]


class PresentOptionsParams(ToolParams):
    prompt: Annotated[str, Field(min_length=1, max_length=8000)]
    choices: Annotated[tuple[Choice, ...], Field(min_length=1, max_length=10)]
    links: Annotated[tuple[ActionButton, ...], Field()] = ()
    expires_in_s: Annotated[int, Field(ge=1, le=604800)] = 86400


class AskUserParams(ToolParams):
    question: Annotated[str, Field(min_length=1, max_length=8000)]
    choices: Annotated[tuple[Choice, ...], Field(max_length=10)] = ()
    free_text: Annotated[bool, Field()] = True
    expires_in_s: Annotated[int, Field(ge=1, le=604800)] = 86400


async def _present(
    service: InteractionServiceContract,
    turn: TurnScope,
    spec: InteractionSpec,
) -> str:
    try:
        interaction, sent = await service.create(turn.channel, turn.chat, spec)
    except MessageDeliveryUncertainError:
        return 'Could not send question: delivery is uncertain. Do not retry automatically.'
    except ChannelError, MessageNotSentError:
        return 'Could not send question.'
    return json.dumps(
        {
            'id': str(interaction.id),
            'status': interaction.status,
            'sent': sent,
            'instruction': SENT_INSTRUCTION
            if sent
            else (
                'The chat cannot receive inline messages. Put this numbered question in your reply: '
                + service.numbered(interaction)
            ),
        },
    )


class PresentOptionsTool(TypedTool[PresentOptionsParams]):
    name = 'present_options'
    params = PresentOptionsParams
    description = (
        'Send a prompt with optional quick replies and links; return immediately.'
    )

    def __init__(
        self,
        service: InteractionServiceContract,
        turn: TurnScope,
    ) -> None:
        self.service = service
        self.turn = turn

    @override
    async def run(self, params: PresentOptionsParams) -> str:
        return await _present(
            self.service,
            self.turn,
            InteractionSpec(
                kind='options',
                prompt=params.prompt,
                choices=params.choices,
                free_text=False,
                links=params.links,
                expires_in_s=params.expires_in_s,
                agent=self.turn.agent,
                account=UUID(self.turn.account) if self.turn.account else None,
                agent_run_id=self.turn.run_id,
            ),
        )


class AskUserTool(TypedTool[AskUserParams]):
    name = 'ask_user'
    params = AskUserParams
    description = 'Ask the person a question with choices or free text; return immediately and end the turn.'

    def __init__(
        self,
        service: InteractionServiceContract,
        turn: TurnScope,
    ) -> None:
        self.service = service
        self.turn = turn

    @override
    async def run(self, params: AskUserParams) -> str:
        return await _present(
            self.service,
            self.turn,
            InteractionSpec(
                kind='ask_user',
                prompt=params.question,
                choices=params.choices,
                free_text=params.free_text,
                expires_in_s=params.expires_in_s,
                agent=self.turn.agent,
                account=UUID(self.turn.account) if self.turn.account else None,
                agent_run_id=self.turn.run_id,
            ),
        )


def build_present_options(
    service: InteractionServiceContract,
    config: BaseModel,
    scope: TurnScope,
) -> PresentOptionsTool:
    if not isinstance(config, PresentOptionsToolConfig):
        raise ToolError('present_options requires PresentOptionsToolConfig')
    return PresentOptionsTool(service, scope)


def build_ask_user(
    service: InteractionServiceContract,
    config: BaseModel,
    scope: TurnScope,
) -> AskUserTool:
    if not isinstance(config, AskUserToolConfig):
        raise ToolError('ask_user requires AskUserToolConfig')
    return AskUserTool(service, scope)
