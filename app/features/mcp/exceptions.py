from app.core.config.exceptions import ConfigError


class UnknownMCPServerReferenceError(ConfigError):
    pass


class UnknownWorkerToolError(LookupError):
    pass
