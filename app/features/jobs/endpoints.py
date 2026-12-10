from datetime import datetime, timedelta
from typing import Annotated, Literal
from urllib.parse import quote, unquote
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from app.contracts.auth import ApiClient
from app.contracts.channels import ATTACHMENT_LIMITS
from app.contracts.jobs import Executor
from app.core.channels import conversation_channel, user_channel_prefix
from app.core.dependencies import Authenticated, Provide
from app.core.exceptions import UnauthorizedError
from lib.router import Depends, Header, Query, Request, Response, Router

from .contracts import JobServiceContract
from .entities import (
    Artifact,
    ClaimedAttempt,
    FailureReason,
    Job,
    JobDetail,
    JobNotify,
    JobPage,
    JobScope,
    JobSpec,
    JobStatus,
    Lease,
    Outcome,
    Published,
    RunEvent,
    SessionMode,
    Steer,
)
from .exceptions import ForbiddenJobsError, InvalidJobError, RunBlobTooLargeError

router = Router()

_CHALLENGE = {'WWW-Authenticate': 'Bearer'}
_MAX_WAIT = 30.0
_FILE_LIMIT = max(ATTACHMENT_LIMITS.values())


class _Body(BaseModel):
    model_config = ConfigDict(extra='forbid')


class CreateJobRequest(_Body):
    kind: Annotated[str, Field(min_length=1, max_length=64, pattern=r'^[a-z0-9._:-]+$')]
    executors: Annotated[list[Executor], Field(min_length=1, max_length=8)]
    # NOTE: how long each executor waits unclaimed before the next in order may claim
    claim_timeout_s: Annotated[int, Field(ge=1, le=3600)] = 45
    payload: Annotated[dict[str, JsonValue], Field()] = {}
    timeout_s: Annotated[int, Field(ge=1, le=86400)] = 1800
    max_attempts: Annotated[int, Field(ge=1, le=10)] = 2
    priority: Annotated[int, Field(ge=-100, le=100)] = 0
    not_before: Annotated[datetime | None, Field()] = None
    # NOTE: how long it may wait unclaimed; null waits forever
    expires_after_s: Annotated[int | None, Field(ge=1)] = 86400
    # NOTE: lets the agents in this conversation see and cancel the job too
    conversation: Annotated[str | None, Field(min_length=1, max_length=256)] = None
    notify: Annotated[JobNotify, Field()] = 'failure'
    session: Annotated[SessionMode, Field()] = 'shared'
    # NOTE: blobs this caller uploaded, handed to the runner to read
    inputs: Annotated[list[UUID], Field(max_length=20)] = []


class SteerRequest(_Body):
    text: Annotated[str, Field(min_length=1, max_length=8000)]


class RenewRequest(_Body):
    # NOTE: steers the harness took; the rest come back on the next renewal
    consumed: Annotated[list[UUID], Field(max_length=100)] = []


class EventsRequest(_Body):
    events: Annotated[list[RunEvent], Field(min_length=1, max_length=100)]


class ClaimRequest(_Body):
    executors: Annotated[list[str], Field(min_length=1)]
    wait: Annotated[float, Field(ge=0, le=_MAX_WAIT)] = 0


class ResultRequest(_Body):
    status: Annotated[Literal['succeeded', 'failed'], Field()]
    output: Annotated[JsonValue, Field()] = None
    error: Annotated[str | None, Field(max_length=4000)] = None
    # NOTE: a failure that may pass, such as a spent quota; omitted means final
    retry_after: Annotated[int | None, Field(ge=0, le=7 * 86400)] = None
    # NOTE: rate_limited rests the executor for retry_after, so other runs skip it too
    reason: Annotated[FailureReason | None, Field()] = None


def _bearer(request: Request) -> str:
    scheme, _, credential = (request.headers.get('authorization') or '').partition(' ')
    return credential.strip() if scheme.lower() == 'bearer' else ''


def _runner(request: Request) -> str:
    runner = Provide(JobServiceContract)(request).runner(_bearer(request))
    if runner is None:
        raise UnauthorizedError('a valid runner token is required', headers=_CHALLENGE)
    return runner


def _attempt_token(request: Request) -> str:
    token = _bearer(request)
    if not token:
        raise UnauthorizedError('an attempt token is required', headers=_CHALLENGE)
    return token


def _scope(client: Annotated[ApiClient, Depends(Authenticated())]) -> JobScope:
    if client.job_executors is None:
        raise ForbiddenJobsError(f'API key {client.key!r} has no access to jobs')
    channel = conversation_channel(client)
    # NOTE: a key speaking for no one user sees every user's jobs under it
    prefix = user_channel_prefix(client.key) if client.asserted_user is None else None
    return JobScope(
        creator=f'http:{channel}',
        executors=client.job_executors,
        channel=channel,
        channel_prefix=prefix,
    )


type Runner = Annotated[str, Depends(_runner)]
type AttemptToken = Annotated[str, Depends(_attempt_token)]
type Caller = Annotated[JobScope, Depends(_scope)]
type Jobs = Annotated[JobServiceContract, Depends(Provide(JobServiceContract))]


@router.post('/v1/runs', status_code=201)
async def create(
    body: CreateJobRequest,
    scope: Caller,
    jobs: Jobs,
    response: Response,
    idempotency_key: Annotated[
        str | None,
        Header(alias='Idempotency-Key', min_length=1, max_length=255),
    ] = None,
) -> Job:
    job, created = await jobs.create(
        scope,
        JobSpec(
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
            notify=body.notify,
            session_mode=body.session,
            inputs=tuple(body.inputs),
        ),
    )
    response.headers['Location'] = f'/v1/runs/{job.id}'
    if not created:
        response.status_code = 200
    return job


@router.get('/v1/runs')
async def list_runs(
    scope: Caller,
    jobs: Jobs,
    status: Annotated[list[JobStatus] | None, Query()] = None,
    kind: Annotated[str | None, Query(max_length=64)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    cursor: Annotated[str | None, Query(max_length=64)] = None,
) -> JobPage:
    return await jobs.list(
        scope,
        statuses=status or (),
        kind=kind,
        limit=limit,
        cursor=cursor,
    )


@router.get('/v1/runs/{run}')
async def get_run(
    run: UUID,
    scope: Caller,
    jobs: Jobs,
    wait: Annotated[float, Query(ge=0, le=_MAX_WAIT)] = 0,
) -> JobDetail:
    return await jobs.get(scope, run, wait)


@router.put('/v1/runs/{run}/cancellation')
async def cancel(run: UUID, scope: Caller, jobs: Jobs) -> Job:
    return await jobs.cancel(scope, run)


@router.post('/v1/runs/{run}/steer', status_code=201)
async def steer(run: UUID, body: SteerRequest, scope: Caller, jobs: Jobs) -> Steer:
    return await jobs.steer(scope, run, body.text)


@router.post('/v1/attempts', status_code=201, response_model=None)
async def claim(
    body: ClaimRequest,
    runner: Runner,
    jobs: Jobs,
    response: Response,
) -> ClaimedAttempt | Response:
    claimed = await jobs.claim(runner, body.executors, body.wait)
    if claimed is None:
        return Response(status_code=204)
    response.headers['Location'] = f'/v1/attempts/{claimed.attempt.id}'
    return claimed


@router.put('/v1/attempts/{attempt}/lease')
async def renew(
    attempt: UUID,
    token: AttemptToken,
    jobs: Jobs,
    body: RenewRequest | None = None,
) -> Lease:
    return await jobs.renew(attempt, token, () if body is None else body.consumed)


@router.post('/v1/attempts/{attempt}/events')
async def publish(
    attempt: UUID,
    body: EventsRequest,
    token: AttemptToken,
    jobs: Jobs,
) -> Published:
    return await jobs.publish(attempt, token, body.events)


@router.get('/v1/attempts/{attempt}/blobs/{blob}', response_class=Response)
async def fetch(attempt: UUID, blob: UUID, token: AttemptToken, jobs: Jobs) -> Response:
    found = await jobs.fetch(attempt, token, blob)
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
    jobs: Jobs,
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
        raise InvalidJobError('send the file as the request body')
    mime = (request.headers.get('content-type') or '').partition(';')[0].strip()
    return await jobs.attach(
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
    jobs: Jobs,
) -> Outcome:
    return await jobs.report(
        attempt,
        token,
        body.status,
        output=body.output,
        error=body.error,
        retry_after=None
        if body.retry_after is None
        else timedelta(seconds=body.retry_after),
        reason=body.reason,
    )
