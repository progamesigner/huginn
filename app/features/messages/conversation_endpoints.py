import asyncio
from collections.abc import AsyncGenerator
from typing import Annotated
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.contracts.auth import ApiClient
from app.contracts.channels import CommandPrivacyContract
from app.core.config.registry import HuginnConfig
from app.core.dependencies import Authenticated, Provide
from app.core.exceptions import InvalidRequestError
from app.core.schema import Collection
from app.core.streaming import SIGNALS, EventResponse, accepts_events, problem_stream
from app.features.conversations.contracts import InteractionAnchorServiceContract
from app.features.identities.contracts import IdentityResolutionServiceContract
from lib.database import DatabaseContract
from lib.guid import GUIDContract
from lib.observability import Logger
from lib.router import (
    Depends,
    EventSourceResponse,
    Header,
    Query,
    Request,
    Response,
    Router,
)
from lib.temporal import ClockContract

from .conversation_http import ConversationHTTP
from .conversation_schemas import (
    ConversationView,
    CreateConversationRequest,
    EventView,
    GroupAgentsRequest,
    GroupAgentsView,
    MembershipRequest,
)

router = Router()
type Client = Annotated[ApiClient, Depends(Authenticated(timeline=True))]
type Database = Annotated[DatabaseContract, Depends(Provide(DatabaseContract))]
type Limit = Annotated[int, Query(ge=1, le=100)]
type PageCursor = Annotated[str | None, Query(max_length=2048)]


def _service(
    request: Request,
    session: AsyncSession,
    client: ApiClient,
) -> ConversationHTTP:
    return ConversationHTTP(
        session,
        Provide(GUIDContract)(request),
        Provide(ClockContract)(request),
        Provide(HuginnConfig)(request),
        client,
        Provide(InteractionAnchorServiceContract)(request),
        Provide(IdentityResolutionServiceContract)(request),
        Provide(CommandPrivacyContract)(request),
    )


@router.get('/v1/conversations')
async def conversations(
    request: Request,
    client: Client,
    database: Database,
    response: Response,
    limit: Limit = 20,
    cursor: PageCursor = None,
    channel: str | None = None,
    chat: str | None = None,
) -> Collection[ConversationView]:
    response.headers['Cache-Control'] = 'no-store'
    async with database.session() as session:
        return await _service(request, session, client).listing(
            channel,
            chat,
            limit,
            cursor,
        )


@router.get('/v1/conversations/{identifier}')
async def conversation(
    identifier: UUID,
    request: Request,
    client: Client,
    database: Database,
    response: Response,
) -> ConversationView:
    response.headers['Cache-Control'] = 'no-store'
    async with database.session() as session:
        return await _service(request, session, client).get(identifier)


@router.post('/v1/conversations', status_code=201)
async def create_conversation(
    body: CreateConversationRequest,
    request: Request,
    client: Client,
    database: Database,
    response: Response,
) -> ConversationView:
    async with database.transaction() as session:
        service = _service(request, session, client)
        if body.group and (body.target is not None or body.thread_key):
            raise InvalidRequestError('A group gets its own target')
        result = (
            await service.create_group(body.agents)
            if body.group
            else await service.create(
                None if body.target is None else body.target.channel,
                None if body.target is None else body.target.chat,
                body.thread_key,
            )
        )
    response.headers['Location'] = f'/v1/conversations/{result.id}'
    response.headers['Cache-Control'] = 'no-store'
    return result


@router.get('/v1/conversations/{identifier}/agents')
async def group_agents(
    identifier: UUID,
    request: Request,
    client: Client,
    database: Database,
    response: Response,
) -> GroupAgentsView:
    response.headers['Cache-Control'] = 'no-store'
    async with database.session() as session:
        return GroupAgentsView(
            agents=await _service(request, session, client).agents(identifier),
        )


@router.put('/v1/conversations/{identifier}/agents')
async def set_group_agents(
    identifier: UUID,
    body: GroupAgentsRequest,
    request: Request,
    client: Client,
    database: Database,
    response: Response,
) -> GroupAgentsView:
    response.headers['Cache-Control'] = 'no-store'
    async with database.transaction() as session:
        agents = await _service(request, session, client).set_agents(
            identifier,
            body.agents,
        )
        return GroupAgentsView(agents=agents)


@router.put('/v1/conversations/{identifier}/membership')
async def membership(
    identifier: UUID,
    body: MembershipRequest,
    request: Request,
    client: Client,
    database: Database,
    response: Response,
) -> ConversationView:
    async with database.transaction() as session:
        result = await _service(request, session, client).set_member(
            identifier,
            body.user,
            present=body.present,
        )
    response.headers['Cache-Control'] = 'no-store'
    return result


@router.put('/v1/conversations/{identifier}/closure')
async def close_conversation(
    identifier: UUID,
    request: Request,
    client: Client,
    database: Database,
    response: Response,
) -> ConversationView:
    async with database.transaction() as session:
        result = await _service(request, session, client).close(identifier)
    response.headers['Cache-Control'] = 'no-store'
    return result


def resume_sequence(value: str | None) -> int:
    if value is None:
        return 0
    if not value.isascii() or not value.isdecimal() or len(value) > 19:
        raise InvalidRequestError('Last-Event-ID must be a non-negative sequence')
    return int(value)


@router.get(
    '/v1/conversations/{identifier}/events',
    response_model=Collection[EventView],
    responses={200: {'content': {'text/event-stream': {'schema': {'type': 'string'}}}}},
)
async def conversation_events(
    identifier: UUID,
    request: Request,
    client: Client,
    database: Database,
    response: Response,
    limit: Limit = 20,
    cursor: PageCursor = None,
    after: Annotated[int | None, Query(ge=0)] = None,
    last_event_id: Annotated[str | None, Header(max_length=64)] = None,
) -> Collection[EventView] | EventSourceResponse:
    if sum(value is not None for value in (cursor, after, last_event_id)) > 1:
        raise InvalidRequestError('Use only one event cursor')
    sequence = resume_sequence(last_event_id) if after is None else after
    async with database.session() as session:
        service = _service(request, session, client)
        page = await service.events(identifier, limit, cursor, after=sequence)
        if cursor is not None:
            sequence_value = service.cursor(
                'conversation-events',
                conversation=str(identifier),
            ).decode(cursor)
            if type(sequence_value) is not int:
                raise InvalidRequestError('Invalid cursor')
            sequence = sequence_value
    response.headers['Cache-Control'] = 'no-store'
    if not accepts_events(request.headers.get('accept', '')):
        return page

    async def follow() -> AsyncGenerator[str]:
        nonlocal sequence
        quiet = 0
        batch = page
        conv_key = f'conversation:{identifier}'
        while True:
            for event in batch.data:
                sequence = event.seq
                yield f'id: {event.seq}\nevent: {event.kind}\ndata: {event.model_dump_json()}\n\n'
            if batch.data:
                quiet = 0
            if batch.next_cursor is None:
                with SIGNALS.subscribe(conv_key) as woke:
                    async with database.session() as session:
                        batch = await _service(request, session, client).events(
                            identifier,
                            100,
                            after=sequence,
                        )
                    if batch.data or batch.next_cursor is not None:
                        continue
                    quiet += 1
                    if quiet >= 30:
                        yield ': ping\n\n'
                        quiet = 0
                    try:
                        await asyncio.wait_for(woke.wait(), timeout=0.5)
                    except TimeoutError:
                        pass
            async with database.session() as session:
                batch = await _service(request, session, client).events(
                    identifier,
                    100,
                    after=sequence,
                )

    return EventResponse(
        problem_stream(follow(), request, Provide(Logger)(request)),
        headers={'Cache-Control': 'no-store', 'X-Accel-Buffering': 'no'},
    )
