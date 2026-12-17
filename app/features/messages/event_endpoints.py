from typing import Annotated
from uuid import UUID

from app.core.dependencies import Provide
from lib.router import Depends, Header, Response, Router

from .event_auth import EventPrincipal, event_principal
from .event_schemas import CreateEvent, EventReceipt, Reaction, Revision
from .events import EventHTTP

router = Router()
type Principal = Annotated[EventPrincipal, Depends(event_principal)]
type Events = Annotated[EventHTTP, Depends(Provide(EventHTTP))]
type Key = Annotated[
    str | None,
    Header(
        alias='Idempotency-Key',
        min_length=1,
        max_length=128,
        pattern=r'^[\x21-\x7e]+$',
    ),
]


@router.post('/v1/events', status_code=201)
async def create(
    body: CreateEvent,
    principal: Principal,
    events: Events,
    response: Response,
    idempotency_key: Key = None,
) -> EventReceipt:
    receipt, replayed = await events.create(body, principal, idempotency_key)
    response.headers['Location'] = f'/v1/events/{receipt.event.id}'
    response.headers['Cache-Control'] = 'no-store'
    if replayed:
        response.status_code = 200
    return receipt


@router.get('/v1/events/{identifier}')
async def get(
    identifier: UUID,
    principal: Principal,
    events: Events,
    response: Response,
) -> EventReceipt:
    response.headers['Cache-Control'] = 'no-store'
    return await events.get(identifier, principal)


@router.post('/v1/events/{identifier}/revisions', status_code=201)
async def revise(
    identifier: UUID,
    body: Revision,
    principal: Principal,
    events: Events,
    response: Response,
    idempotency_key: Key = None,
) -> EventReceipt:
    receipt, replayed = await events.mutate(
        identifier,
        principal,
        'revision',
        body,
        key=idempotency_key,
    )
    response.headers['Location'] = f'/v1/events/{receipt.event.id}'
    response.headers['Cache-Control'] = 'no-store'
    if replayed:
        response.status_code = 200
    return receipt


@router.put('/v1/events/{identifier}/retraction')
async def retract(
    identifier: UUID,
    principal: Principal,
    events: Events,
    response: Response,
    idempotency_key: Key = None,
) -> EventReceipt:
    response.headers['Cache-Control'] = 'no-store'
    return (
        await events.mutate(identifier, principal, 'retraction', key=idempotency_key)
    )[0]


@router.put('/v1/events/{identifier}/reaction')
async def react(
    identifier: UUID,
    body: Reaction,
    principal: Principal,
    events: Events,
    response: Response,
    idempotency_key: Key = None,
) -> EventReceipt:
    response.headers['Cache-Control'] = 'no-store'
    return (
        await events.mutate(
            identifier,
            principal,
            'reaction',
            emoji=body.emoji,
            key=idempotency_key,
        )
    )[0]


@router.delete('/v1/events/{identifier}/reaction')
async def unreact(
    identifier: UUID,
    principal: Principal,
    events: Events,
    response: Response,
    idempotency_key: Key = None,
) -> EventReceipt:
    response.headers['Cache-Control'] = 'no-store'
    return (
        await events.mutate(identifier, principal, 'reaction', key=idempotency_key)
    )[0]
