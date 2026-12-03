from datetime import timedelta
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from app.core.dependencies import Provide
from app.core.exceptions import UnauthorizedError
from lib.router import Depends, Request, Response, Router

from .contracts import JobServiceContract
from .entities import ClaimedAttempt, Lease, Outcome

router = Router()

_CHALLENGE = {'WWW-Authenticate': 'Bearer'}
_MAX_WAIT = 30.0


class _Body(BaseModel):
    model_config = ConfigDict(extra='forbid')


class ClaimRequest(_Body):
    executors: Annotated[list[str], Field(min_length=1)]
    wait: Annotated[float, Field(ge=0, le=_MAX_WAIT)] = 0


class OutcomeRequest(_Body):
    status: Annotated[Literal['succeeded', 'failed'], Field()]
    result: Annotated[JsonValue, Field()] = None
    error: Annotated[str | None, Field(max_length=4000)] = None
    # NOTE: a failure that may pass, such as a spent quota; omitted means final
    retry_after: Annotated[int | None, Field(ge=0, le=7 * 86400)] = None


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


type Runner = Annotated[str, Depends(_runner)]
type AttemptToken = Annotated[str, Depends(_attempt_token)]
type Jobs = Annotated[JobServiceContract, Depends(Provide(JobServiceContract))]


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
async def renew(attempt: UUID, token: AttemptToken, jobs: Jobs) -> Lease:
    return await jobs.renew(attempt, token)


@router.put('/v1/attempts/{attempt}/outcome')
async def report(
    attempt: UUID,
    body: OutcomeRequest,
    token: AttemptToken,
    jobs: Jobs,
) -> Outcome:
    return await jobs.report(
        attempt,
        token,
        body.status,
        result=body.result,
        error=body.error,
        retry_after=None
        if body.retry_after is None
        else timedelta(seconds=body.retry_after),
    )
