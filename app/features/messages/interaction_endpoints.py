from typing import Annotated
from uuid import UUID

from app.contracts.auth import ApiClient
from app.core.dependencies import Authenticated, Provide
from app.features.interactions.entities import Interaction, ResponseInput
from lib.router import Depends, Header, Query, Response, Router

from .event_auth import EventPrincipal
from .event_endpoints import Key as MutationKey
from .event_schemas import EventReceipt
from .events import EventHTTP
from .interactions import CreateInteraction, InteractionHTTP
from .schemas import CancelInteractionRequest

router = Router()

type Caller = Annotated[ApiClient, Depends(Authenticated())]
type Interactions = Annotated[InteractionHTTP, Depends(Provide(InteractionHTTP))]


@router.post('/v1/interactions', status_code=201)
async def create(
    body: CreateInteraction,
    client: Caller,
    interactions: Interactions,
    response: Response,
    idempotency_key: Annotated[
        str | None,
        Header(alias='Idempotency-Key', min_length=1, max_length=128),
    ] = None,
) -> Interaction:
    result, replayed = await interactions.create(body, client, idempotency_key)
    response.headers['Location'] = f'/v1/interactions/{result.id}'
    if replayed:
        response.status_code = 200
    return result


@router.get('/v1/interactions/{identifier}')
async def get(
    identifier: UUID,
    client: Caller,
    interactions: Interactions,
    wait: Annotated[float, Query(ge=0, le=30)] = 0,
) -> Interaction:
    return await interactions.get(identifier, client, wait)


@router.put('/v1/interactions/{identifier}/answer')
async def respond(
    identifier: UUID,
    body: ResponseInput,
    client: Caller,
    interactions: Interactions,
) -> Interaction:
    return await interactions.respond(identifier, body, client)


@router.put('/v1/interactions/{identifier}/cancellation')
async def cancel(
    identifier: UUID,
    client: Caller,
    response: Response,
    events: Annotated[EventHTTP, Depends(Provide(EventHTTP))],
    body: CancelInteractionRequest | None = None,
    idempotency_key: MutationKey = None,
) -> EventReceipt:
    response.headers['Cache-Control'] = 'no-store'
    return (
        await events.mutate(
            identifier,
            EventPrincipal(client),
            'cancellation',
            label=body.label if body else None,
            key=idempotency_key,
        )
    )[0]
