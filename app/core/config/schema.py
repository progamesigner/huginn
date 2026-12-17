from pydantic import BaseModel, ConfigDict


class ConfigValue(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra='forbid')


class InheritedDefault:
    """Keep explicit defaults when omission inherits a value from another config node."""
