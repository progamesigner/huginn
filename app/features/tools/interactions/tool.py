import json
from typing import Annotated, Literal, override

from pydantic import BaseModel, Field

from app.contracts.channels import (
    ActionButton,
    ChannelNotifierContract,
    ContentBlock,
    MessageOptions,
    MessageUrgency,
)
from app.core.exceptions import AppError
from app.features.agents.contracts import ToolParams, TypedTool
from app.features.agents.entities import TurnScope
from app.features.tools.config import ToolConfig
from app.features.tools.exceptions import ToolError


class ReplySegmentToolConfig(ToolConfig):
    kind: Annotated[Literal['reply_segment'], Field()]


class ReactToolConfig(ToolConfig):
    kind: Annotated[Literal['react'], Field()]


class ReplySegmentParams(ToolParams):
    text: Annotated[str, Field(min_length=1, max_length=8000)]
    urgency: Annotated[MessageUrgency, Field()] = 'normal'
    sensitive: Annotated[bool, Field()] = False
    blocks: Annotated[tuple[ContentBlock, ...], Field()] = ()
    actions: Annotated[tuple[ActionButton, ...], Field()] = ()
    reply_to: Annotated[str | None, Field()] = None


class ReactParams(ToolParams):
    emoji: Annotated[str, Field(min_length=1, max_length=16)]
    message_id: Annotated[str | None, Field(min_length=1)] = None


class ReplySegmentTool(TypedTool[ReplySegmentParams]):
    name = 'reply_segment'
    params = ReplySegmentParams
    description = (
        'Send an immediate message segment to the current chat with optional '
        'semantic blocks (collapsible, callout, code, diff, kv_list, table, spoiler) '
        'and action buttons (decision, link, copy).'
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
        for button in params.actions:
            if (
                button.kind == 'decision'
                and not 1 <= len(button.value.encode('utf-8')) <= 64
            ):
                return (
                    f'Decision button {button.label!r} value must be 1-64 UTF-8 bytes; '
                    'use a short, non-empty value.'
                )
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
