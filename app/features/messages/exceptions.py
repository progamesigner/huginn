from app.core.codespaces import Code
from app.core.exceptions import AppError, ForbiddenAgentError, ForbiddenTargetError

__all__ = ('ForbiddenAgentError', 'ForbiddenTargetError')


class InvalidModelOptionsError(AppError):
    status = 422
    code = Code.INVALID_MODEL_OPTIONS


class ConversationBusyError(AppError):
    status = 409
    code = Code.CONVERSATION_BUSY


class UnroutableRequestError(AppError):
    status = 400
    code = Code.UNROUTABLE_REQUEST


class AttachmentTooLargeError(AppError):
    status = 413
    code = Code.ATTACHMENT_TOO_LARGE


class UnsupportedAttachmentError(AppError):
    status = 415
    code = Code.UNSUPPORTED_ATTACHMENT


class InvalidAttachmentError(AppError):
    status = 400
    code = Code.INVALID_ATTACHMENT


class BlobNotFoundError(AppError):
    status = 404
    code = Code.BLOB_NOT_FOUND


class IdempotencyMismatchError(AppError):
    status = 422
    code = Code.IDEMPOTENCY_MISMATCH


class IdempotencyInProgressError(AppError):
    status = 409
    code = Code.IDEMPOTENCY_IN_PROGRESS


class MessageNotFoundError(AppError):
    status = 404
    code = Code.MESSAGE_NOT_FOUND


class MessageMutationBusyError(AppError):
    status = 503
    code = Code.MESSAGE_MUTATION_BUSY


class IdempotencyFailedError(AppError):
    status = 409
    code = Code.IDEMPOTENCY_FAILED
