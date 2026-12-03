from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from app.core.dependencies import Provide
from app.core.exceptions import UnauthorizedError
from lib.router import Depends, Request, Response, Router

from .contracts import JobServiceContract
from .entities import ClaimedJob

router = Router()

_CHALLENGE = {'WWW-Authenticate': 'Bearer'}
_MAX_WAIT = 30.0


class _Body(BaseModel):
    model_config = ConfigDict(extra='forbid')


class ClaimRequest(_Body):
    executors: Annotated[list[str], Field(min_length=1)]
    wait: Annotated[float, Field(ge=0, le=_MAX_WAIT)] = 0


class HeldRequest(_Body):
    token: Annotated[str, Field(min_length=1)]


class FinishRequest(HeldRequest):
    succeeded: Annotated[bool, Field()]
    result: Annotated[JsonValue, Field()] = None
    error: Annotated[str | None, Field(max_length=4000)] = None


class HeartbeatResponse(BaseModel):
    status: str
    cancelled: bool


class FinishResponse(BaseModel):
    status: str


def _runner(request: Request) -> str:
    scheme, _, credential = (request.headers.get('authorization') or '').partition(' ')
    jobs = Provide(JobServiceContract)(request)
    runner = jobs.runner(credential.strip()) if scheme.lower() == 'bearer' else None
    if runner is None:
        raise UnauthorizedError('a valid runner token is required', headers=_CHALLENGE)
    return runner


type Runner = Annotated[str, Depends(_runner)]
type Jobs = Annotated[JobServiceContract, Depends(Provide(JobServiceContract))]


@router.post('/v1/jobs/claim', response_model=None)
async def claim(
    body: ClaimRequest,
    runner: Runner,
    jobs: Jobs,
) -> ClaimedJob | Response:
    claimed = await jobs.claim(runner, body.executors, body.wait)
    return claimed if claimed is not None else Response(status_code=204)


@router.post('/v1/jobs/{job}/heartbeat')
async def heartbeat(
    job: UUID,
    body: HeldRequest,
    _runner: Runner,
    jobs: Jobs,
) -> HeartbeatResponse:
    held = await jobs.heartbeat(job, body.token)
    return HeartbeatResponse(status=held.status, cancelled=held.status == 'cancelled')


@router.post('/v1/jobs/{job}/finish')
async def finish(
    job: UUID,
    body: FinishRequest,
    _runner: Runner,
    jobs: Jobs,
) -> FinishResponse:
    done = await jobs.finish(
        job,
        body.token,
        succeeded=body.succeeded,
        result=body.result,
        error=body.error,
    )
    return FinishResponse(status=done.status)
