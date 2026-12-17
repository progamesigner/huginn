from collections.abc import Sequence
from typing import Annotated

from pydantic import AfterValidator

from app.contracts.runs import ExecutorSelection, ExecutorTarget


def executor_selection(value: ExecutorTarget) -> ExecutorSelection:
    return ExecutorSelection(executor=value) if isinstance(value, str) else value


def unique_executor_targets(
    values: Sequence[ExecutorTarget],
) -> Sequence[ExecutorTarget]:
    seen = set[tuple[str, str | None]]()
    for value in values:
        selection = executor_selection(value)
        pair = (selection.executor, selection.model)
        if pair in seen:
            raise ValueError(f'duplicate executor/model pair: {pair!r}')
        seen.add(pair)
    return values


type ExecutorChoices = Annotated[
    tuple[ExecutorTarget, ...],
    AfterValidator(unique_executor_targets),
]
