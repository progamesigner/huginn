from collections.abc import Mapping

from pydantic import JsonValue, ValidationError

from app.contracts.channels import ReplyArtifact
from lib.llm import ToolCallSegment, ToolResultSegment
from lib.observability import Logger

from .contracts import ExecutionAccess, Tool, ToolResult
from .exceptions import (
    ApprovalRequiredError,
    ApprovalUnavailableError,
    DelegationError,
    DuplicateToolNameError,
    ToolRecordingError,
    ToolRefusedError,
)

type Instances = dict[str, Tool]
type ToolOutcome = tuple[ToolResultSegment, tuple[ReplyArtifact, ...]]


class ToolSet:
    logger: Logger
    tools: Instances

    def __init__(
        self,
        tools: Mapping[str, Tool] | None = None,
        *,
        logger: Logger,
    ) -> None:
        self.logger = logger.bind(component='tools')
        self.tools = dict(tools or {})
        self.dynamic_instructions = list[str]()
        # NOTE: tools the policy keeps from the model, so a call of one says why
        self.refused = set[str]()

    def add(self, name: str, tool: Tool) -> None:
        if name in self.tools:
            raise DuplicateToolNameError(f'tool {name!r} is already in the set')

        self.tools[name] = tool

    def schemas(self) -> tuple[JsonValue, ...]:
        return tuple(
            {
                'type': 'function',
                'function': {
                    'name': name,
                    'description': tool.description,
                    'parameters': tool.schema(),
                },
            }
            for name, tool in self.tools.items()
        )

    async def execute(self, call: ToolCallSegment) -> ToolOutcome:
        if call.name in self.refused:
            return _failed(call, refusal(call.name))

        if call.name not in self.tools:
            available = ', '.join(sorted(self.tools)) or 'none'
            return _failed(
                call,
                f'unknown tool {call.name!r}; available: {available}',
            )

        tool = self.tools[call.name]
        try:
            output = await tool.invoke(call.arguments)
        except ToolRecordingError, ApprovalUnavailableError:
            raise
        except DelegationError as error:
            return _failed(call, str(error), error.artifacts)
        except ToolRefusedError as error:
            # NOTE: a step cannot wait for a person, and its excuse is no answer
            if isinstance(error, ApprovalRequiredError) and _in_step():
                raise ApprovalUnavailableError(str(error)) from error
            return _failed(call, str(error))
        except ValidationError as error:
            return _failed(call, str(error))
        except Exception as error:
            self.logger.exception('Tool %s raised while executing', call.name)
            return _failed(call, f'tool {call.name!r} failed: {_describe(error)}')

        result = output if isinstance(output, ToolResult) else ToolResult(text=output)
        return (
            ToolResultSegment(tool_call_id=call.id, content=result.text, error=False),
            result.artifacts,
        )


def _in_step() -> bool:
    context = ExecutionAccess.current()
    return context is not None and bool(context.depth and context.shared_budget)


def refusal(name: str) -> str:
    return f'tool {name!r} is denied by the permission policy'


def _describe(error: Exception) -> str:
    # NOTE: some errors (httpx2 timeouts) carry no message, so the type is all
    # the model has to tell what went wrong
    name = type(error).__name__
    return f'{name}: {error}' if str(error) else name


def _failed(
    call: ToolCallSegment,
    content: str,
    artifacts: tuple[ReplyArtifact, ...] = (),
) -> ToolOutcome:
    return (
        ToolResultSegment(tool_call_id=call.id, content=content, error=True),
        artifacts,
    )
