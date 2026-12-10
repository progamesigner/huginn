from app.core.codespaces import Code
from app.core.config.exceptions import ConfigError
from app.core.exceptions import AppError


class JobError(Exception):
    pass


class JobNotFoundError(AppError):
    status = 404
    code = Code.JOB_NOT_FOUND


class ForbiddenExecutorError(AppError):
    status = 403
    code = Code.FORBIDDEN_EXECUTOR


class JobConflictError(AppError):
    status = 409
    code = Code.JOB_CONFLICT


class AttemptConflictError(AppError):
    status = 409
    code = Code.ATTEMPT_CONFLICT


class InvalidJobError(AppError):
    status = 400
    code = Code.INVALID_JOB


class ForbiddenJobsError(AppError):
    status = 403
    code = Code.FORBIDDEN_JOBS


class RunBlobNotFoundError(AppError):
    status = 404
    code = Code.RUN_BLOB_NOT_FOUND


class RunBlobTooLargeError(AppError):
    status = 413
    code = Code.RUN_BLOB_TOO_LARGE


class InvalidRunnerConfigError(ConfigError):
    pass
