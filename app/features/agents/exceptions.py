from app.contracts.channels import ReplyArtifact
from app.contracts.notices import Notice, NoticeParam
from app.core.config import exceptions as config_errors
from app.core.config.exceptions import ConfigError

MissingModelError = config_errors.MissingModelError


class AgentError(Exception):
    pass


class DuplicateToolNameError(AgentError):
    pass


class MalformedToolCallError(AgentError):
    pass


class UnroutableError(AgentError):
    pass


class UnservableModelError(AgentError):
    pass


class AmbiguousInstructionsError(ConfigError):
    pass


class UnknownAgentReferenceError(ConfigError):
    pass


class UnknownProviderReferenceError(ConfigError):
    pass


class ProviderModelMismatchError(ConfigError):
    pass


class ReservedAgentNameError(ConfigError):
    pass


class TooManyRouterCandidatesError(ConfigError):
    pass


class RouterShadowError(ConfigError):
    pass


class RouterThresholdError(ConfigError):
    pass


class ToolRefusedError(AgentError, ValueError):
    """The gate stopped a tool call; the message is safe for the model."""


class ApprovalRequiredError(ToolRefusedError):
    """The call needs a person's approval that it does not have."""


class TurnLostError(AgentError):
    pass


class ToolRecordingError(AgentError):
    """A tool audit could not be stored; the execution must fail."""


class BudgetSpentError(AgentError):
    """The shared budget cannot pay for another model call."""


class DelegationError(AgentError):
    """A delegated task ended without a final answer; the message is safe to show."""

    def __init__(
        self,
        message: str,
        artifacts: tuple[ReplyArtifact, ...] = (),
    ) -> None:
        super().__init__(message)
        self.artifacts = artifacts


class ApprovalUnavailableError(DelegationError):
    """A child's tool call needs an approval that cannot be waited for; the child ends."""


class ScopedCommandError(ValueError):
    def __init__(self, code: str, **params: NoticeParam) -> None:
        super().__init__(code)
        self.notice = Notice(code=code, params=params)
