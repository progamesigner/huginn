from app.core.codespaces import Code
from app.core.exceptions import AppError


class TaskNotFoundError(AppError):
    status = 404
    code = Code.TASK_NOT_FOUND


class TaskConflictError(AppError):
    status = 409
    code = Code.TASK_CONFLICT


class InvalidTaskError(AppError):
    status = 400
    code = Code.INVALID_TASK
