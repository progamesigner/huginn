from typing import Annotated

from app.contracts.auth import ApiClient
from app.contracts.channels import ChannelNotifierContract, MessageOptions
from app.core.dependencies import Authenticated, Provide
from app.features.conversations.contracts import ConversationAnchorServiceContract
from lib.guid import GUIDContract
from lib.router import (
    Depends,
    EventSourceResponse,
    Header,
    Request,
    RequestValidationError,
    Response,
    Router,
)

from .exceptions import ForbiddenAgentError, ForbiddenTargetError
from .handlers import ChatHandlers
from .replay import ReplayTurns
from .schemas import (
    ChatRequest,
    CompatibleMessage,
    CompatibleRequest,
    Completion,
    PushedMessage,
    PushMessageRequest,
    UploadedBlob,
)

router = Router()


@router.post('/v1/chat')
async def chat(
    ask: ChatRequest,
    client: Annotated[ApiClient, Depends(Authenticated())],
    handlers: Annotated[ChatHandlers, Depends(Provide(ChatHandlers))],
    idempotency_key: Annotated[
        str | None,
        Header(min_length=1, max_length=128, pattern=r'^[\x21-\x7e]+$'),
    ] = None,
) -> EventSourceResponse:
    return await handlers.native(ask, client, idempotency_key)


@router.get('/v1/chat/turns/{identifier}/events')
async def resume(
    identifier: str,
    client: Annotated[ApiClient, Depends(Authenticated())],
    replays: Annotated[ReplayTurns, Depends(Provide(ReplayTurns))],
    last_event_id: Annotated[int, Header(ge=0)] = 0,
) -> EventSourceResponse:
    return EventSourceResponse(
        await replays.open(identifier, client, last_event_id),
        headers={'Cache-Control': 'no-store', 'X-Accel-Buffering': 'no'},
    )


@router.put('/v1/chat/turns/{identifier}/cancellation', status_code=204)
async def cancel(
    identifier: str,
    client: Annotated[ApiClient, Depends(Authenticated())],
    replays: Annotated[ReplayTurns, Depends(Provide(ReplayTurns))],
) -> Response:
    await replays.cancel(identifier, client)
    return Response(status_code=204)


@router.post('/v1/messages', status_code=201)
async def push_message(
    body: PushMessageRequest,
    client: Annotated[ApiClient, Depends(Authenticated())],
    notifier: Annotated[
        ChannelNotifierContract,
        Depends(Provide(ChannelNotifierContract)),
    ],
    anchors: Annotated[
        ConversationAnchorServiceContract,
        Depends(Provide(ConversationAnchorServiceContract)),
    ],
    guid: Annotated[GUIDContract, Depends(Provide(GUIDContract))],
) -> PushedMessage:
    if body.agent is not None and body.agent not in client.agents:
        raise ForbiddenAgentError(f'API key may not target agent {body.agent!r}')
    target = client.messages
    if target is not None:
        if (body.channel is not None and body.channel != target.channel) or (
            body.chat is not None and body.chat != target.chat
        ):
            raise ForbiddenTargetError('API key may not target this channel or chat')
        channel, chat = target.channel, target.chat
    else:
        missing = [name for name in ('channel', 'chat') if getattr(body, name) is None]
        if missing:
            raise RequestValidationError(
                [
                    {'type': 'missing', 'loc': ('body', name), 'msg': 'Field required'}
                    for name in missing
                ]
            )
        channel, chat = body.channel, body.chat
    if channel is None or chat is None:
        raise RuntimeError('push target was not resolved')
    options = (
        MessageOptions(
            urgency=body.urgency,
            sensitive=body.sensitive,
            blocks=body.blocks,
            actions=body.actions,
        )
        if body.blocks or body.actions or body.urgency != 'normal' or body.sensitive
        else None
    )
    sent = await notifier.notify(channel, chat, body.text, options=options)
    external_id = sent.external_id if sent is not None else f'push:{guid.generate()}'
    anchor_id = await anchors.record(
        channel,
        chat,
        external_id,
        'external_push',
        agent=body.agent,
        context=body.context,
    )
    return PushedMessage(
        anchor_id=anchor_id,
        channel=channel,
        chat=chat,
        external_message_id=external_id,
    )


@router.post('/v1/blobs', status_code=201)
async def upload(
    request: Request,
    client: Annotated[ApiClient, Depends(Authenticated())],
    handlers: Annotated[ChatHandlers, Depends(Provide(ChatHandlers))],
) -> UploadedBlob:
    return await handlers.upload(request, client)


@router.get('/v1/blobs/{blob}', response_class=Response)
async def blob(
    blob: str,
    client: Annotated[ApiClient, Depends(Authenticated())],
    handlers: Annotated[ChatHandlers, Depends(Provide(ChatHandlers))],
) -> Response:
    return await handlers.download(blob, client)


# NOTE: response_model=None because the shape depends on `stream` -- fastapi cannot
# build one schema for "an SSE stream or a whole completion"
@router.post('/openai/v1/chat/completions', response_model=None)
async def completions(
    ask: CompatibleRequest,
    client: Annotated[ApiClient, Depends(Authenticated())],
    handlers: Annotated[ChatHandlers, Depends(Provide(ChatHandlers))],
) -> EventSourceResponse | Completion:
    return await handlers.openai(ask, client)


@router.post('/anthropic/v1/messages', response_model=None)
async def messages(
    ask: CompatibleRequest,
    client: Annotated[ApiClient, Depends(Authenticated())],
    handlers: Annotated[ChatHandlers, Depends(Provide(ChatHandlers))],
) -> EventSourceResponse | CompatibleMessage:
    return await handlers.anthropic(ask, client)
