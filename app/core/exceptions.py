from typing import ClassVar

from .codespaces import Code


class AppError(Exception):
    status: ClassVar[int]
    code: ClassVar[Code]

    message: str
    headers: dict[str, str] | None

    links: dict[str, str] | None

    def __init__(
        self,
        message: str,
        headers: dict[str, str] | None = None,
        *,
        links: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.headers = headers
        self.links = links


class InternalServerError(AppError):
    status = 500
    code = Code.UNKNOWN_ERROR


class UnauthorizedError(AppError):
    status = 401
    code = Code.UNAUTHORIZED


class InvalidRequestError(AppError):
    status = 400
    code = Code.INVALID_REQUEST


class NotFoundError(AppError):
    status = 404
    code = Code.NOT_FOUND


class PayloadTooLargeError(AppError):
    status = 413
    code = Code.PAYLOAD_TOO_LARGE


class ForbiddenTargetError(AppError):
    status = 403
    code = Code.FORBIDDEN_TARGET


class ForbiddenAgentError(AppError):
    status = 403
    code = Code.FORBIDDEN_AGENT


class RunCancelledError(AppError):
    status = 403
    code = Code.RUN_CANCELLED
