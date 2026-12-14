from typing import Annotated
from uuid import UUID

from app.contracts.auth import ApiClient
from app.core.dependencies import Authenticated, Provide
from lib.router import (
    Depends,
    EventSourceResponse,
    Header,
    Request,
    Response,
    Router,
)

from .handlers import ChatHandlers
from .lifecycle import MessageLifecycle
from .push import PushMessages
from .replay import ReplayTurns
from .schemas import (
    ChatRequest,
    CompatibleMessage,
    CompatibleRequest,
    Completion,
    EditMessageRequest,
    MutationResult,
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
    response: Response,
    client: Annotated[ApiClient, Depends(Authenticated())],
    pushes: Annotated[PushMessages, Depends(Provide(PushMessages))],
    idempotency_key: Annotated[
        str | None,
        Header(min_length=1, max_length=128, pattern=r'^[\x21-\x7e]+$'),
    ] = None,
) -> PushedMessage:
    receipt, replayed = await pushes.send(body, client, idempotency_key)
    if replayed:
        response.status_code = 200
    return receipt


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


type Lifecycle = Annotated[MessageLifecycle, Depends(Provide(MessageLifecycle))]
type Caller = Annotated[ApiClient, Depends(Authenticated())]
type MutationKey = Annotated[
    str | None,
    Header(min_length=1, max_length=128, pattern=r'^[\x21-\x7e]+$'),
]


@router.patch('/v1/messages/{anchor_id}')
async def edit_message(
    anchor_id: UUID,
    body: EditMessageRequest,
    client: Caller,
    lifecycle: Lifecycle,
    idempotency_key: MutationKey = None,
) -> MutationResult:
    return await lifecycle.mutate(anchor_id, client, 'edit', body, idempotency_key)


@router.delete('/v1/messages/{anchor_id}')
async def delete_message(
    anchor_id: UUID,
    client: Caller,
    lifecycle: Lifecycle,
    idempotency_key: MutationKey = None,
) -> MutationResult:
    return await lifecycle.mutate(anchor_id, client, 'delete', None, idempotency_key)
