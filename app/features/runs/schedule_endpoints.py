from typing import Annotated
from uuid import UUID

from app.contracts.auth import ApiClient
from app.core.dependencies import Authenticated, Provide
from app.core.schema import Collection
from lib.router import Depends, Query, Response, Router

from .schedule_http import ScheduleHTTP
from .schedule_schemas import CreateSchedule, PatchSchedule, ScheduleView

router = Router()
type Client = Annotated[ApiClient, Depends(Authenticated())]
type Schedules = Annotated[ScheduleHTTP, Depends(Provide(ScheduleHTTP))]


@router.get('/v1/schedules')
async def listing(
    client: Client,
    schedules: Schedules,
    response: Response,
    channel: str | None = None,
    chat: str | None = None,
    agent: str | None = None,
    cursor: Annotated[str | None, Query(max_length=2048)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> Collection[ScheduleView]:
    response.headers['Cache-Control'] = 'no-store'
    return await schedules.listing(client, channel, chat, agent, cursor, limit)


@router.post('/v1/schedules', status_code=201)
async def create(
    body: CreateSchedule,
    client: Client,
    schedules: Schedules,
    response: Response,
) -> ScheduleView:
    saved = await schedules.create(body, client)
    response.headers['Location'] = f'/v1/schedules/{saved.id}'
    response.headers['Cache-Control'] = 'no-store'
    return saved


@router.patch('/v1/schedules/{identifier}')
async def patch(
    identifier: UUID,
    body: PatchSchedule,
    client: Client,
    schedules: Schedules,
    response: Response,
) -> ScheduleView:
    response.headers['Cache-Control'] = 'no-store'
    return await schedules.patch(identifier, body, client)


@router.delete('/v1/schedules/{identifier}', status_code=204)
async def delete(identifier: UUID, client: Client, schedules: Schedules) -> Response:
    await schedules.delete(identifier, client)
    return Response(status_code=204)
