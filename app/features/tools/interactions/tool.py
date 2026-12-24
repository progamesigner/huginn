import json
from typing import Annotated, Literal, override
from uuid import UUID

from pydantic import BaseModel, Field, JsonValue, field_validator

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
from app.features.agents.contracts import ToolOutput, ToolParams, TypedTool
from app.features.agents.entities import TurnScope
from app.features.interactions.contracts import InteractionServiceContract
from app.features.interactions.entities import (
    MARK,
    ActionProposal,
    Choice,
    InteractionSpec,
)
from app.features.tools.config import ToolConfig
from app.features.tools.exceptions import ToolError
from lib.guid import parse_guid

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


class ModelAuthoredTool[P: ToolParams](TypedTool[P]):
    """A tool that posts model text; it cannot carry the mark of an approval card."""

    @override
    async def invoke(self, arguments: str) -> ToolOutput:
        try:
            # NOTE: decoded first, so an escaped mark is found too
            arguments = json.dumps(json.loads(arguments), ensure_ascii=False)
        except ValueError:
            pass
        return await super().invoke(arguments.replace(MARK, ''))


class ReplySegmentTool(ModelAuthoredTool[ReplySegmentParams]):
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
                thread_key=self.turn.thread_key,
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


class ProposeActionToolConfig(ToolConfig):
    kind: Annotated[Literal['propose_action'], Field()]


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


class ProposeActionParams(ToolParams):
    prompt: Annotated[str, Field(min_length=1, max_length=1000)]
    payload: Annotated[dict[str, JsonValue], Field(min_length=1)]


async def _present(
    service: InteractionServiceContract,
    turn: TurnScope,
    spec: InteractionSpec,
) -> str:
    try:
        interaction, sent = await service.create(
            turn.channel,
            turn.chat,
            spec,
            thread_key=turn.thread_key,
        )
    except MessageDeliveryUncertainError:
        return 'Could not send question: delivery is uncertain. Do not retry automatically.'
    except ChannelError, MessageNotSentError:
        return 'Could not send question.'
    if not sent:
        instruction = (
            'The chat cannot receive inline messages. Put this numbered question in your reply: '
            + service.numbered(interaction)
        )
    elif spec.worker_attempt is not None:
        instruction = (
            'End the turn immediately. Huginn will resume this session '
            'when the answer is ready.'
        )
    else:
        instruction = SENT_INSTRUCTION
    return json.dumps(
        {
            'id': str(interaction.id),
            'status': interaction.status,
            'sent': sent,
            'instruction': instruction,
        },
    )


class PresentOptionsTool(ModelAuthoredTool[PresentOptionsParams]):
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
                author_agent=self.turn.agent,
                denied_tools=tuple(sorted(self.turn.denied_tools)),
                participants=self.turn.participants,
                kind='options',
                prompt=params.prompt,
                choices=params.choices,
                free_text=False,
                links=params.links,
                expires_in_s=params.expires_in_s,
                agent=self.turn.agent,
                account=UUID(self.turn.account) if self.turn.account else None,
                agent_run_id=self.turn.run_id,
                agent_run_claim=self.turn.run_claim,
            ),
        )


class AskUserTool(ModelAuthoredTool[AskUserParams]):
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
        account = UUID(self.turn.account) if self.turn.account else None
        worker_attempt = (
            self.turn.worker_attempt
            if self.turn.worker and self.turn.run_id is not None and account is not None
            else None
        )
        return await _present(
            self.service,
            self.turn,
            InteractionSpec(
                author_agent=self.turn.agent,
                denied_tools=tuple(sorted(self.turn.denied_tools)),
                participants=self.turn.participants,
                kind='ask_user',
                prompt=params.question,
                choices=params.choices,
                free_text=params.free_text,
                expires_in_s=params.expires_in_s,
                agent=self.turn.agent if worker_attempt is None else None,
                account=account,
                agent_run_id=self.turn.run_id,
                agent_run_claim=self.turn.run_claim,
                worker_attempt=worker_attempt,
            ),
        )


class ProposeActionTool(ModelAuthoredTool[ProposeActionParams]):
    name = 'propose_action'
    params = ProposeActionParams
    description = (
        'Ask the person who started this worker run to approve a specific action. '
        'They see the prompt and the full JSON payload. This tool returns an '
        'interaction ID and does not authorize execution.'
    )

    def __init__(self, service: InteractionServiceContract, turn: TurnScope) -> None:
        self.service = service
        self.turn = turn

    @staticmethod
    def approver(scope: TurnScope) -> UUID | None:
        if not scope.worker or scope.run_id is None or scope.worker_attempt is None:
            return None
        account = parse_guid(scope.account)
        return (
            account if account is not None and str(account) == scope.account else None
        )

    @override
    async def run(self, params: ProposeActionParams) -> str:
        account = self.approver(self.turn)
        if account is None:
            return 'Action proposals require a background worker run with a linked account.'
        try:
            summary = json.dumps(
                {'prompt': params.prompt, 'payload': params.payload},
                sort_keys=True,
                separators=(',', ':'),
                ensure_ascii=False,
                allow_nan=False,
            )
            length = len(summary.encode())
        except ValueError:
            return 'The action proposal must contain valid JSON.'
        if length > 3500:
            return 'The action proposal must fit in 3500 bytes of JSON.'
        proposal = ActionProposal(
            author_agent=self.turn.agent,
            denied_tools=tuple(sorted(self.turn.denied_tools)),
            participants=self.turn.participants,
            account=account,
            agent_run_id=self.turn.run_id,
            agent_run_claim=self.turn.run_claim,
            worker_attempt=self.turn.worker_attempt,
            prompt='Action approval requested',
            payload=params.payload,
        )
        try:
            interaction, sent = await self.service.create(
                self.turn.channel,
                self.turn.chat,
                proposal,
                delivery=MessageOptions(
                    blocks=(ContentBlock(kind='code', language='json', body=summary),),
                ),
                thread_key=self.turn.thread_key,
            )
        except MessageDeliveryUncertainError:
            return 'Approval request delivery is uncertain. Do not retry automatically.'
        except ChannelError, MessageNotSentError:
            return 'Could not send the approval request.'
        if not sent:
            return 'Could not send the approval request.'
        return json.dumps(
            {
                'id': str(interaction.id),
                'status': interaction.status,
                'instruction': (
                    'End the turn immediately and wait for Huginn to resume this session. '
                    'Do not execute the proposed action.'
                ),
            },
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


def build_propose_action(
    service: InteractionServiceContract,
    config: BaseModel,
    scope: TurnScope,
) -> ProposeActionTool:
    if not isinstance(config, ProposeActionToolConfig):
        raise ToolError('propose_action requires ProposeActionToolConfig')
    return ProposeActionTool(service, scope)
