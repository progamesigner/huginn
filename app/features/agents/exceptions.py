from app.contracts.notices import Notice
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


class ToolRecordingError(AgentError):
    """A tool audit could not be stored; the execution must fail."""


class ScopedCommandError(ValueError):
    def __init__(self, code: str, *, name: str | None = None) -> None:
        super().__init__(code)
        self.notice = Notice(
            code=code,
            params={'name': name} if name is not None else {},
        )
