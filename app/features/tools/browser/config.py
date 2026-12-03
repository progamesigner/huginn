from typing import Annotated, Literal

from pydantic import Field, SecretStr

from app.features.tools.config import ToolConfig


class BrowserToolConfig(ToolConfig):
    kind: Annotated[Literal['browser'], Field()]
    # NOTE: a CDP websocket URL; browserless carries its token in the query string
    endpoint: Annotated[SecretStr, Field()]
    timeout: Annotated[float, Field(gt=0, allow_inf_nan=False)] = 30.0
    idle: Annotated[float, Field(gt=0, allow_inf_nan=False)] = 600.0
    max_chars: Annotated[int, Field(gt=0)] = 20_000
