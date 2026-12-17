from collections.abc import Mapping
from http import HTTPStatus

from pydantic import BaseModel, JsonValue
from starlette.exceptions import HTTPException

from lib.router import JSONResponse, Request, RequestValidationError, Response

from .codespaces import Code
from .exceptions import AppError, InternalServerError


class Problem(BaseModel):
    type: str
    title: str
    status: int
    detail: str
    instance: str
    code: int
    error: str
    request_id: str | None = None
    links: dict[str, str] | None = None
    details: list[dict[str, JsonValue]] | None = None


def problem_response(
    request: Request,
    status: int,
    code: Code,
    detail: str,
    *,
    headers: Mapping[str, str] | None = None,
    links: dict[str, str] | None = None,
    details: list[dict[str, JsonValue]] | None = None,
) -> Response:
    problem = Problem(
        type=f'urn:huginn:problem:{code.name.lower()}',
        title=HTTPStatus(status).phrase,
        status=status,
        detail=detail,
        instance=request.url.path,
        code=int(code),
        error=code.name,
        request_id=getattr(request.state, 'request_id', None),
        details=details,
        links=links,
    )
    return JSONResponse(
        status_code=status,
        content=problem.model_dump(exclude_none=True)
        | {
            'request_id': problem.request_id,
        },
        headers=headers,
        media_type='application/problem+json',
    )


async def render_app_error(request: Request, error: AppError) -> Response:
    return problem_response(
        request,
        error.status,
        error.code,
        error.message,
        headers=error.headers,
        links=error.links,
    )


async def render_http_error(request: Request, error: HTTPException) -> Response:
    code = {
        404: Code.NOT_FOUND,
        405: Code.METHOD_NOT_ALLOWED,
        413: Code.PAYLOAD_TOO_LARGE,
        401: Code.UNAUTHORIZED,
    }.get(error.status_code, Code.INVALID_REQUEST)
    return problem_response(
        request,
        error.status_code,
        code,
        HTTPStatus(error.status_code).phrase,
        headers=error.headers,
    )


async def render_validation_error(
    request: Request,
    error: RequestValidationError,
) -> Response:
    details = list[dict[str, JsonValue]](
        [
            {
                'loc': list(issue.get('loc', ())),
                'msg': str(issue.get('msg', '')),
                'type': str(issue.get('type', '')),
            }
            for issue in error.errors()
        ],
    )
    return problem_response(
        request,
        422,
        Code.INVALID_REQUEST,
        'request is invalid',
        details=details,
    )


async def render_unexpected_error(request: Request, error: Exception) -> Response:
    return await render_app_error(request, InternalServerError('internal server error'))
