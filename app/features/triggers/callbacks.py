import secrets
from datetime import timedelta
from typing import Annotated, Literal, override

from pydantic import BaseModel, Field, HttpUrl, JsonValue

from app.core.claims import acting_claim
from app.features.agents.contracts import ToolParams, TypedTool
from app.features.agents.entities import TurnScope
from app.features.conversations.providers import check_claim
from app.features.tools.config import ToolConfig
from app.features.tools.exceptions import ToolError
from lib.database import DatabaseContract
from lib.guid import GUIDContract, parse_guid
from lib.temporal import ClockContract

from .contracts import CallbackServiceContract
from .entities import CallbackSpec, IssuedCallback
from .repositories.deliveries import DeliveryRepository

KIND = 'create_callback'


class CallbackService(CallbackServiceContract):
    def __init__(
        self,
        database: DatabaseContract,
        guid: GUIDContract,
        clock: ClockContract,
    ) -> None:
        self.database = database
        self.guid = guid
        self.clock = clock

    @override
    async def issue(self, spec: CallbackSpec) -> IssuedCallback:
        id, token = self.guid.generate(), secrets.token_urlsafe(32)
        context = dict[str, JsonValue]()
        if spec.note is not None:
            context['note'] = spec.note
        if spec.denied_tools:
            context['denied_tools'] = list(spec.denied_tools)
        if spec.participants:
            context['participants'] = list(spec.participants)
        if spec.thread_key:
            context['thread_key'] = spec.thread_key
        async with self.database.transaction() as session:
            await DeliveryRepository(session).issue_callback(
                id,
                token,
                spec.agent,
                spec.channel,
                spec.chat,
                spec.account,
                spec.run_claim.run if spec.run_claim else None,
                context,
                spec.max_uses,
                spec.expires_at,
                self.clock.now(),
            )
            # NOTE: after the chat, which every other writer locks before the run
            await check_claim(session, spec.run_claim, 'work')
        return IssuedCallback(
            id=id,
            token=token,
            path=f'/v1/callbacks/{token}',
            expires_at=spec.expires_at,
            max_uses=spec.max_uses,
        )


class CallbackToolConfig(ToolConfig):
    kind: Annotated[Literal['create_callback'], Field()]
    # NOTE: where callers reach Huginn; without it the tool hands out a bare path
    base_url: Annotated[HttpUrl | None, Field()] = None
    max_ttl_s: Annotated[int, Field(ge=60, le=30 * 86400)] = 7 * 86400
    max_uses: Annotated[int, Field(ge=1, le=100)] = 10


class CallbackParams(ToolParams):
    note: Annotated[
        str | None,
        Field(description='What the callback is for; it comes back with the call.'),
    ] = None
    expires_in_s: Annotated[
        int,
        Field(ge=60, description='Seconds the URL stays valid.'),
    ] = 86400
    max_uses: Annotated[
        int,
        Field(ge=1, description='How many calls the URL accepts.'),
    ] = 1


class CreateCallbackTool(TypedTool[CallbackParams]):
    name = KIND
    params = CallbackParams
    description = (
        'Create a URL that another system can POST to later. Each call brings its body '
        'back to this conversation as a new turn for you, with the note attached. Use it '
        'to wait for a build, a payment, a review or any other outside event.'
    )
    inherits_to_child = False

    def __init__(
        self,
        service: CallbackServiceContract,
        clock: ClockContract,
        config: CallbackToolConfig,
        scope: TurnScope,
    ) -> None:
        self.service = service
        self.clock = clock
        self.config = config
        self.scope = scope

    @override
    async def run(self, params: CallbackParams) -> str:
        if params.expires_in_s > self.config.max_ttl_s:
            return f'A callback may last at most {self.config.max_ttl_s} seconds.'
        if params.max_uses > self.config.max_uses:
            return f'A callback may accept at most {self.config.max_uses} calls.'
        issued = await self.service.issue(
            CallbackSpec(
                agent=self.scope.agent,
                channel=self.scope.channel,
                chat=self.scope.chat,
                thread_key=self.scope.thread_key,
                account=parse_guid(self.scope.account),
                run_claim=acting_claim(self.scope),
                note=params.note,
                denied_tools=tuple(sorted(self.scope.denied_tools)),
                participants=self.scope.participants,
                max_uses=params.max_uses,
                expires_at=self.clock.now() + timedelta(seconds=params.expires_in_s),
            ),
        )
        base = '' if self.config.base_url is None else str(self.config.base_url)
        return (
            f'POST to {base.rstrip("/")}{issued.path} until '
            f'{issued.expires_at:%Y-%m-%d %H:%M} UTC, at most {issued.max_uses} time(s).'
        )


def build_create_callback(
    service: CallbackServiceContract,
    clock: ClockContract,
    config: BaseModel,
    scope: TurnScope,
) -> CreateCallbackTool:
    if not isinstance(config, CallbackToolConfig):
        raise ToolError(
            f'{KIND} requires CallbackToolConfig, got {type(config).__name__}',
        )
    return CreateCallbackTool(service, clock, config, scope)
