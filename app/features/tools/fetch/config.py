from typing import Annotated, Literal

from pydantic import Field

from app.features.tools.config import ToolConfig


class FetchToolConfig(ToolConfig):
    kind: Annotated[Literal['fetch'], Field()]
    timeout: Annotated[float, Field(gt=0, allow_inf_nan=False)] = 20.0
    max_bytes: Annotated[int, Field(gt=0)] = 2_000_000
    max_chars: Annotated[int, Field(gt=0)] = 40_000
