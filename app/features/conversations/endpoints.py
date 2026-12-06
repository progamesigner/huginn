from typing import Annotated
from uuid import UUID

from app.contracts.auth import ApiClient
from app.core.channels import conversation_channel
from app.core.dependencies import Authenticated, Provide
from app.core.exceptions import InvalidRequestError
from lib.database import DatabaseContract
from lib.router import Depends, Query, Response, Router

from .repositories.history import ConversationHistoryRepository
from .schemas import ConversationHistory, ConversationList

router = Router()


def _channel(client: Annotated[ApiClient, Depends(Authenticated())]) -> str:
    if client.asserted_user is None:
        raise InvalidRequestError('X-Huginn-User is required')
    return conversation_channel(client)


type Channel = Annotated[str, Depends(_channel)]
type Database = Annotated[DatabaseContract, Depends(Provide(DatabaseContract))]
type Limit = Annotated[int, Query(ge=1, le=100)]


@router.get('/v1/conversations')
async def conversations(
    channel: Channel,
    database: Database,
    response: Response,
    limit: Limit = 20,
    cursor: UUID | None = None,
) -> ConversationList:
    response.headers['Cache-Control'] = 'no-store'
    async with database.session() as session:
        return await ConversationHistoryRepository(session).listing(
            channel,
            limit,
            cursor,
        )


@router.get('/v1/conversations/{conversation:path}')
async def conversation_history(
    conversation: str,
    channel: Channel,
    database: Database,
    response: Response,
    limit: Limit = 20,
    cursor: UUID | None = None,
) -> ConversationHistory:
    response.headers['Cache-Control'] = 'no-store'
    async with database.session() as session:
        return await ConversationHistoryRepository(session).history(
            channel,
            conversation,
            limit,
            cursor,
        )
