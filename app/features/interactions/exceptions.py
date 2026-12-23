from app.contracts.channels import MessageMutationUnavailableError
from app.core.codespaces import Code
from app.core.exceptions import AppError

from .entities import Interaction

# NOTE: the turn that sent the card failed or was cancelled, so its button does nothing
RUN_ENDED = 'run_ended'


class InteractionNotFoundError(AppError):
    status = 404
    code = Code.INTERACTION_NOT_FOUND


class InteractionRefusedError(AppError):
    status = 409
    code = Code.INTERACTION_REFUSED

    def __init__(self, message: str, *, reason: str = 'refused') -> None:
        super().__init__(message)
        self.reason = reason


class CommittedInteractionMutationError(MessageMutationUnavailableError):
    def __init__(
        self,
        detail: str,
        interaction: Interaction | None,
        *,
        pending: bool = False,
    ) -> None:
        super().__init__(detail)
        self.interaction = interaction
        self.pending = pending
