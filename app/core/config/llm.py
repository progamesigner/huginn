from typing import Annotated, Literal

from pydantic import Field, SecretStr, field_validator

from app.core.config.schema import ConfigValue
from lib.llm import Adapter, CapabilityOverrides, ModelRef

from .exceptions import MissingModelError


class ProviderConfig(ConfigValue):
    type: Annotated[Literal['llm'], Field()] = 'llm'
    adapter: Annotated[Adapter, Field()]
    api_key: Annotated[SecretStr, Field()]
    models: Annotated[dict[str, CapabilityOverrides] | None, Field()] = None
    base_url: Annotated[str | None, Field()] = None

    @field_validator(
        'models',
        mode='before',
        json_schema_input_type=list[str] | dict[str, CapabilityOverrides] | None,
    )
    @classmethod
    def normalize_models(cls, value: object) -> object:
        if isinstance(value, (list, tuple)):
            if any(not isinstance(name, str) for name in value):
                raise ValueError('models must contain model names')
            return {name: {} for name in value}
        return value


def parse_model_ref(model: str, path: str = 'model') -> ModelRef:
    provider, separator, name = model.partition('/')
    if not separator or not provider or not name:
        raise MissingModelError(f'{path}: {model!r} must be provider/model')
    return ModelRef(model=name, provider=provider)
