from app.core.codespaces import Code
from app.core.exceptions import AppError


class DecisionUnavailableError(AppError):
    status = 503
    code = Code.DECISION_UNAVAILABLE
