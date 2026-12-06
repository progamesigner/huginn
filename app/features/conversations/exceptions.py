from app.core.codespaces import Code
from app.core.exceptions import AppError


class ConversationError(Exception):
    pass


class NoTurnsToCompactError(ConversationError):
    pass


class ConversationNotFoundError(AppError):
    status = 404
    code = Code.CONVERSATION_NOT_FOUND
