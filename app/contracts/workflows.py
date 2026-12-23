from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

type WorkflowName = Annotated[str, Field(pattern=r'^[A-Za-z0-9_][A-Za-z0-9_-]*$')]


class WorkflowStep(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra='forbid')

    id: WorkflowName
    agent: Annotated[str, Field(min_length=1)]
    task: Annotated[str, Field(min_length=1)]
    needs: tuple[str, ...] = ()
    # NOTE: a step that lists no tools gets none, unlike an ordinary subagent
    tools: tuple[str, ...] = ()


class WorkflowBudget(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra='forbid')

    llm_calls: int
    tool_calls: int
    tokens: int
    # NOTE: largest output of one model call when the agent sets no limit
    completion_tokens: int


class WorkflowStart(BaseModel):
    """A validated copy of one workflow and its input; the file is not read again."""

    model_config = ConfigDict(strict=True, frozen=True, extra='forbid')

    name: str
    digest: str = ''
    guidance: str = ''
    budget: WorkflowBudget
    steps: tuple[WorkflowStep, ...]
    inputs: dict[str, str]
