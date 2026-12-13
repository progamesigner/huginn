from app.core.codespaces import Code
from app.core.exceptions import AppError


class InteractionNotFoundError(AppError):
    status = 404
    code = Code.INTERACTION_NOT_FOUND


class InteractionRefusedError(AppError):
    status = 409
    code = Code.INTERACTION_REFUSED
