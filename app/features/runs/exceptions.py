from uuid import UUID

from app.core.codespaces import Code
from app.core.config.exceptions import ConfigError
from app.core.exceptions import AppError


class RunError(Exception):
    pass


class RunNotFoundError(AppError):
    status = 404
    code = Code.RUN_NOT_FOUND


class ForbiddenExecutorError(AppError):
    status = 403
    code = Code.FORBIDDEN_EXECUTOR


class RunConflictError(AppError):
    status = 409
    code = Code.RUN_CONFLICT


class AttemptConflictError(AppError):
    status = 409
    code = Code.ATTEMPT_CONFLICT


class RunCancelledError(AppError):
    status = 403
    code = Code.RUN_CANCELLED


class InvalidRunError(AppError):
    status = 400
    code = Code.INVALID_RUN


class ForbiddenRunsError(AppError):
    status = 403
    code = Code.FORBIDDEN_RUNS


class RunBlobNotFoundError(AppError):
    status = 404
    code = Code.RUN_BLOB_NOT_FOUND


class RunBlobTooLargeError(AppError):
    status = 413
    code = Code.RUN_BLOB_TOO_LARGE


class InvalidRunnerConfigError(ConfigError):
    pass


class StreamExpiredError(AppError):
    status = 410
    code = Code.STREAM_EXPIRED

    def __init__(self, message: str, *, run: UUID | None = None) -> None:
        url = f'/v1/runs/{run}' if run is not None else None
        super().__init__(
            message,
            headers={'Link': f'<{url}>; rel="canonical"'} if url else None,
            links={'run': url} if url else None,
        )
