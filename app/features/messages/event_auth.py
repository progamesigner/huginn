import hashlib
from dataclasses import dataclass, field

from app.contracts.auth import ApiClient, ApiMessageTarget, AuthContract
from app.core.dependencies import Authenticated, Provide
from app.core.exceptions import InvalidRequestError, UnauthorizedError
from app.features.runs.entities import Run
from app.features.runs.providers import RunRepository
from lib.database import DatabaseContract
from lib.guid import GUIDContract
from lib.router import Request
from lib.temporal import ClockContract


@dataclass(frozen=True)
class EventPrincipal:
    client: ApiClient
    run: Run | None = None
    token: str | None = field(default=None, repr=False)

    @property
    def identity(self) -> str:
        return (
            self.client.key
            if self.token is None
            else 'attempt:' + hashlib.sha256(self.token.encode()).hexdigest()
        )


async def event_principal(request: Request) -> EventPrincipal:
    scheme, _, token = request.headers.get('authorization', '').partition(' ')
    token = token.strip() if scheme.lower() == 'bearer' else ''
    if not token:
        raise UnauthorizedError(
            'A bearer token is required',
            headers={'WWW-Authenticate': 'Bearer'},
        )
    if Provide(AuthContract)(request).authenticate(token) is not None:
        return EventPrincipal(Authenticated(timeline=True)(request))
    database = Provide(DatabaseContract)(request)
    async with database.session() as session:
        run = (
            await RunRepository(
                session,
                Provide(GUIDContract)(request),
            ).event_credential(token, Provide(ClockContract)(request).now())
            if token
            else None
        )
    if (
        run is None
        or run.origin_channel is None
        or run.origin_chat is None
        or run.agent == 'unknown'
    ):
        raise UnauthorizedError(
            'A valid API key or active bound attempt token is required',
            headers={'WWW-Authenticate': 'Bearer'},
        )
    if request.headers.get('x-huginn-user') is not None:
        raise InvalidRequestError('Attempt credentials cannot assert X-Huginn-User')
    client = ApiClient(
        key='attempt:' + str(run.id),
        agents=frozenset({run.agent}),
        agent=run.agent,
        messages=ApiMessageTarget(run.origin_channel, run.origin_chat),
    )
    return EventPrincipal(client, run, token)
