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


class InvalidRunnerConfigError(ConfigError):
    pass
