import json
from typing import Annotated

from sqlalchemy import text

from app.contracts.auth import ApiClient
from app.contracts.channels import ChannelNotifierContract
from app.core.dependencies import Authenticated, Provide
from lib.database import DatabaseContract
from lib.guid import GUIDContract
from lib.router import Depends, EventSourceResponse, Header, Request, Response, Router
from lib.temporal import ClockContract

from .exceptions import ForbiddenAgentError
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
    database: Annotated[DatabaseContract, Depends(Provide(DatabaseContract))],
    guid: Annotated[GUIDContract, Depends(Provide(GUIDContract))],
    clock: Annotated[ClockContract, Depends(Provide(ClockContract))],
) -> PushedMessage:
    if body.agent is not None and body.agent not in client.agents:
        raise ForbiddenAgentError(f'API key may not target agent {body.agent!r}')
    await notifier.notify(body.channel, body.chat, body.text)
    now = clock.now()
    anchor_id = guid.generate()
    async with database.transaction() as session:
        conversation_id = (
            await session.execute(
                text(
                    'INSERT INTO public.conversation '
                    '(id, channel, chat_id, created_at, updated_at) '
                    'VALUES (:id, :channel, :chat, :now, :now) '
                    'ON CONFLICT (channel, chat_id) '
                    'DO UPDATE SET updated_at = EXCLUDED.updated_at '
                    'RETURNING id',
                ),
                {
                    'id': guid.generate(),
                    'channel': body.channel,
                    'chat': body.chat,
                    'now': now,
                },
            )
        ).scalar_one()
        await session.execute(
            text(
                'INSERT INTO public.conversation_anchor '
                '(id, conversation_id, external_message_id, kind, agent, context, created_at) '
                "VALUES (:id, :conversation_id, :external_id, 'external_push', :agent, "
                'CAST(:context AS jsonb), :now)',
            ),
            {
                'id': anchor_id,
                'conversation_id': conversation_id,
                'external_id': f'push:{anchor_id}',
                'agent': body.agent,
                'context': json.dumps(body.context, ensure_ascii=False),
                'now': now,
            },
        )
    return PushedMessage(anchor_id=anchor_id, channel=body.channel, chat=body.chat)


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
