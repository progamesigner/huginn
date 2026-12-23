from datetime import datetime, timedelta
from typing import Annotated, Literal, Self
from urllib.parse import quote, unquote
from uuid import UUID

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    model_validator,
)

from app.contracts.auth import ApiClient
from app.contracts.channels import ATTACHMENT_LIMITS
from app.contracts.runs import Executor, ExecutorTarget, RunStreamContract
from app.core.channels import conversation_channel, user_channel_prefix
from app.core.dependencies import Authenticated, Provide
from app.core.exceptions import InvalidRequestError, UnauthorizedError
from app.core.executors import unique_executor_targets
from app.core.schema import Collection
from app.core.streaming import EventResponse, accepts_events, problem_stream
from app.features.identities.contracts import IdentityResolutionServiceContract
from app.features.identities.entities import LinkedPrincipal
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

from .contracts import RunServiceContract
from .entities import (
    Artifact,
    ClaimedAttempt,
    FailureReason,
    Lease,
    Outcome,
    Published,
    Run,
    RunDetail,
    RunEvent,
    RunNotify,
    RunScope,
    RunSpec,
    RunStatus,
    SessionMode,
    Steer,
    check_kind,
)
from .exceptions import ForbiddenRunsError, InvalidRunError, RunBlobTooLargeError
from .streams import RunEvents, RunEventView

router = Router()

_CHALLENGE = {'WWW-Authenticate': 'Bearer'}
_MAX_WAIT = 30.0
_FILE_LIMIT = max(ATTACHMENT_LIMITS.values())


class _Body(BaseModel):
    model_config = ConfigDict(extra='forbid')


class CreateRunRequest(_Body):
    kind: Annotated[str, Field(min_length=1, max_length=64, pattern=r'^[a-z0-9._:-]+$')]
    executors: Annotated[
        list[ExecutorTarget],
        AfterValidator(unique_executor_targets),
        Field(min_length=1, max_length=8),
    ]
    # NOTE: how long each executor waits unclaimed before the next in order may claim
    claim_timeout_s: Annotated[int, Field(ge=1, le=3600)] = 45
    payload: Annotated[dict[str, JsonValue], Field()] = {}
    timeout_s: Annotated[int, Field(ge=1, le=86400)] = 1800
    max_attempts: Annotated[int, Field(ge=1, le=10)] = 2
    priority: Annotated[int, Field(ge=-100, le=100)] = 0
    not_before: Annotated[datetime | None, Field()] = None
    # NOTE: how long it may wait unclaimed; null waits forever
    expires_after_s: Annotated[int | None, Field(ge=1)] = 86400
    # NOTE: lets the agents in this conversation see and cancel the run too
    conversation: Annotated[str | None, Field(min_length=1, max_length=256)] = None
    # NOTE: a topic of that conversation, with its own history and workspace
    thread_key: Annotated[str, Field(max_length=256)] = ''
    notify: Annotated[RunNotify, Field()] = 'failure'
    session: Annotated[SessionMode, Field()] = 'shared'
    # NOTE: blobs this caller uploaded, handed to the runner to read
    inputs: Annotated[list[UUID], Field(max_length=20)] = []

    @model_validator(mode='after')
    def thread_has_conversation(self) -> Self:
        if self.thread_key and self.conversation is None:
            raise ValueError('thread_key needs the conversation it belongs to')
        return self


class SteerRequest(_Body):
    text: Annotated[str, Field(min_length=1, max_length=8000)]


class RenewRequest(_Body):
    # NOTE: steers the harness took; the rest come back on the next renewal
    consumed: Annotated[list[UUID], Field(max_length=100)] = []


class EventsRequest(_Body):
    events: Annotated[list[RunEvent], Field(min_length=1, max_length=100)]


class ClaimRequest(_Body):
    executors: Annotated[list[Executor], Field(min_length=1)]
    wait: Annotated[float, Field(ge=0, le=_MAX_WAIT)] = 0


class ResultRequest(_Body):
    status: Annotated[Literal['succeeded', 'failed'], Field()]
    output: Annotated[JsonValue, Field()] = None
    error: Annotated[str | None, Field(max_length=4000)] = None
    # NOTE: a failure that may pass, such as a spent quota; omitted means final
    retry_after: Annotated[int | None, Field(ge=0, le=7 * 86400)] = None
    # NOTE: rate_limited rests the executor; session_lost starts over from the full history
    reason: Annotated[FailureReason | None, Field()] = None
    scope: Annotated[Literal['executor', 'model'], Field()] = 'executor'


def _bearer(request: Request) -> str:
    scheme, _, credential = (request.headers.get('authorization') or '').partition(' ')
    return credential.strip() if scheme.lower() == 'bearer' else ''


def _runner(request: Request) -> str:
    runner = Provide(RunServiceContract)(request).runner(_bearer(request))
    if runner is None:
        raise UnauthorizedError('a valid runner token is required', headers=_CHALLENGE)
    return runner


def _attempt_token(request: Request) -> str:
    token = _bearer(request)
    if not token:
        raise UnauthorizedError('an attempt token is required', headers=_CHALLENGE)
    return token


def _scope(client: Annotated[ApiClient, Depends(Authenticated())]) -> RunScope:
    if client.run_executors is None:
        raise ForbiddenRunsError(f'API key {client.key!r} has no access to runs')
    channel = conversation_channel(client)
    # NOTE: a key speaking for no one user sees every user's runs under it
    prefix = user_channel_prefix(client.key) if client.asserted_user is None else None
    return RunScope(
        creator=f'http:{channel}',
        executors=None if client.run_executors == '*' else client.run_executors,
        executor_models=dict(reversed(client.run_executor_models)),
        channel=channel,
        channel_prefix=prefix,
        agents=client.agents,
        bound_channel=None if client.messages is None else client.messages.channel,
        bound_chat=None if client.messages is None else client.messages.chat,
    )


type Runner = Annotated[str, Depends(_runner)]
type AttemptToken = Annotated[str, Depends(_attempt_token)]
type Caller = Annotated[RunScope, Depends(_scope)]
type Runs = Annotated[RunServiceContract, Depends(Provide(RunServiceContract))]
type Identities = Annotated[
    IdentityResolutionServiceContract,
    Depends(Provide(IdentityResolutionServiceContract)),
]


@router.post('/v1/runs', status_code=201)
async def create(
    body: CreateRunRequest,
    scope: Caller,
    runs: Runs,
    response: Response,
    idempotency_key: Annotated[
        str | None,
        Header(alias='Idempotency-Key', min_length=1, max_length=255),
    ] = None,
) -> Run:
    check_kind(body.kind)
    run, created = await runs.create(
        scope,
        RunSpec(
            kind=body.kind,
            executors=tuple(body.executors),
            payload=body.payload,
            timeout_s=body.timeout_s,
            claim_timeout_s=body.claim_timeout_s,
            max_attempts=body.max_attempts,
            priority=body.priority,
            not_before=body.not_before,
            expires_after=None
            if body.expires_after_s is None
            else timedelta(seconds=body.expires_after_s),
            idempotency_key=idempotency_key,
            origin=(scope.channel or '', body.conversation),
            thread_key=body.thread_key,
            notify=body.notify,
            session_mode=body.session,
            inputs=tuple(body.inputs),
        ),
    )
    response.headers['Location'] = f'/v1/runs/{run.id}'
    if not created:
        response.status_code = 200
    return run


@router.get('/v1/runs')
async def list_runs(
    scope: Caller,
    runs: Runs,
    status: Annotated[list[RunStatus] | None, Query()] = None,
    kind: Annotated[str | None, Query(max_length=64)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    cursor: Annotated[str | None, Query(max_length=2048)] = None,
) -> Collection[Run]:
    page = await runs.list(
        scope,
        statuses=status or (),
        kind=kind,
        limit=limit,
        cursor=cursor,
    )
    return Collection(data=list(page.runs), next_cursor=page.next_cursor)


@router.get('/v1/runs/{run}')
async def get_run(
    run: UUID,
    scope: Caller,
    runs: Runs,
    wait: Annotated[float, Query(ge=0, le=_MAX_WAIT)] = 0,
) -> RunDetail:
    return await runs.get(scope, run, wait)


@router.put('/v1/runs/{run}/cancellation')
async def cancel(run: UUID, scope: Caller, runs: Runs) -> Run:
    return await runs.cancel(scope, run)


@router.post('/v1/runs/{run}/steers', status_code=201)
async def steer(
    run: UUID,
    body: SteerRequest,
    scope: Caller,
    runs: Runs,
    client: Annotated[ApiClient, Depends(Authenticated())],
    identities: Identities,
) -> Steer:
    return await runs.steer(scope, run, body.text, await _account(client, identities))


async def _account(
    client: ApiClient,
    identities: IdentityResolutionServiceContract,
) -> UUID | None:
    """The account of the person a key speaks for, when that person is linked."""
    if client.asserted_user is None:
        return None
    principal = await identities.resolve('http', client.key, client.asserted_user)
    return principal.user_id if isinstance(principal, LinkedPrincipal) else None


@router.post('/v1/attempts', status_code=201, response_model=None)
async def claim(
    request: Request,
    body: ClaimRequest,
    runner: Runner,
    runs: Runs,
    response: Response,
) -> ClaimedAttempt | Response:
    claimed = await runs.claim(
        runner,
        body.executors,
        body.wait,
        request.is_disconnected,
    )
    if claimed is None:
        return Response(status_code=204)
    response.headers['Location'] = f'/v1/attempts/{claimed.attempt.id}'
    return claimed


@router.put('/v1/attempts/{attempt}/lease')
async def renew(
    attempt: UUID,
    token: AttemptToken,
    runs: Runs,
    body: RenewRequest | None = None,
) -> Lease:
    return await runs.renew(attempt, token, () if body is None else body.consumed)


@router.post('/v1/attempts/{attempt}/events')
async def publish(
    attempt: UUID,
    body: EventsRequest,
    token: AttemptToken,
    runs: Runs,
) -> Published:
    return await runs.publish(attempt, token, body.events)


@router.get('/v1/attempts/{attempt}/blobs/{blob}', response_class=Response)
async def fetch(attempt: UUID, blob: UUID, token: AttemptToken, runs: Runs) -> Response:
    found = await runs.fetch(attempt, token, blob)
    return Response(
        content=found.data,
        media_type=found.mime,
        headers={
            'Cache-Control': 'private, no-store',
            'X-Content-Type-Options': 'nosniff',
            **({'X-Filename': quote(found.filename)} if found.filename else {}),
        },
    )


@router.post('/v1/attempts/{attempt}/blobs', status_code=201)
async def attach(
    attempt: UUID,
    request: Request,
    token: AttemptToken,
    runs: Runs,
    filename: Annotated[str | None, Header(alias='X-Filename', max_length=1024)] = None,
) -> Artifact:
    declared = request.headers.get('content-length')
    if declared is not None and declared.isdigit() and int(declared) > _FILE_LIMIT:
        raise RunBlobTooLargeError(f'files are limited to {_FILE_LIMIT} bytes')
    data = bytearray()
    async for chunk in request.stream():
        data.extend(chunk)
        if len(data) > _FILE_LIMIT:
            raise RunBlobTooLargeError(f'files are limited to {_FILE_LIMIT} bytes')
    if not data:
        raise InvalidRunError('send the file as the request body')
    mime = (request.headers.get('content-type') or '').partition(';')[0].strip()
    return await runs.attach(
        attempt,
        token,
        mime or 'application/octet-stream',
        bytes(data),
        None if filename is None else unquote(filename),
    )


@router.put('/v1/attempts/{attempt}/result')
async def report(
    attempt: UUID,
    body: ResultRequest,
    token: AttemptToken,
    runs: Runs,
) -> Outcome:
    return await runs.report(
        attempt,
        token,
        body.status,
        output=body.output,
        error=body.error,
        retry_after=None
        if body.retry_after is None
        else timedelta(seconds=body.retry_after),
        reason=body.reason,
        scope=body.scope,
    )


@router.get(
    '/v1/runs/{run}/events',
    response_model=Collection[RunEventView],
    responses={200: {'content': {'text/event-stream': {'schema': {'type': 'string'}}}}},
)
async def run_events(
    run: UUID,
    request: Request,
    response: Response,
    scope: Caller,
    runs: Runs,
    cursor: Annotated[str | None, Query(max_length=2048)] = None,
    after: Annotated[str | None, Query(max_length=128)] = None,
    last_event_id: Annotated[str | None, Header(max_length=128)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> Collection[RunEventView] | EventSourceResponse:
    if sum(value is not None for value in (cursor, after, last_event_id)) > 1:
        raise InvalidRequestError('Use only one run event cursor')
    detail = await runs.get(scope, run)
    stream = Provide(RunStreamContract)(request)
    reader = RunEvents(stream)
    position = cursor or after or last_event_id

    async def refresh() -> Run:
        return (await runs.get(scope, run)).run

    response.headers['Cache-Control'] = 'no-store'
    if accepts_events(request.headers.get('accept', '')):
        current, snapshot = await reader.snapshot(
            detail.run,
            position,
            100,
            refresh=refresh,
        )
        return EventResponse(
            problem_stream(
                reader.follow(current, position, refresh=refresh, first=snapshot),
                request,
                Provide(Logger)(request),
            ),
            headers={'Cache-Control': 'no-store', 'X-Accel-Buffering': 'no'},
        )
    page = await reader.page(detail.run, position, limit, refresh=refresh)
    return page
