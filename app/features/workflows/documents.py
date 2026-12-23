import re
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from graphlib import CycleError, TopologicalSorter
from pathlib import PurePosixPath

import yaml
from pydantic import ValidationError

from app.contracts.workflows import WorkflowStep

from .entities import Workflow, WorkflowFront
from .exceptions import WorkflowError

# NOTE: always the whole text after the command, whether or not `inputs` is declared
INPUT = 'input'
_MAX_FILE = 64 * 1024
_MAX_FRONTMATTER = 16 * 1024
_MAX_TASK = 8 * 1024
_MAX_INPUT = 16 * 1024
# NOTE: a task may repeat a placeholder, so its filled-in text needs its own limit
_MAX_RENDERED = 256 * 1024
_NAME = re.compile(r'[^\s/\\@]+')
_PLACEHOLDER = re.compile(r'\{\{(.*?)\}\}', re.DOTALL)


def _limit(path: str, text: str, limit: int) -> None:
    _limit_size(path, len(text.encode()), limit)


def _limit_size(path: str, size: int, limit: int) -> None:
    if size > limit:
        raise WorkflowError(f'{path}: larger than {limit} bytes')


def split_frontmatter(text: str) -> tuple[dict[object, object], str]:
    _limit('file', text, _MAX_FILE)
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].strip() != '---':
        raise WorkflowError('frontmatter: missing')
    end = next((i for i in range(1, len(lines)) if lines[i].strip() == '---'), None)
    if end is None:
        raise WorkflowError('frontmatter: not closed')
    source = ''.join(lines[1:end])
    _limit('frontmatter', source, _MAX_FRONTMATTER)
    try:
        front = yaml.safe_load(source)
    except (yaml.YAMLError, ValueError, RecursionError) as error:
        raise WorkflowError('frontmatter: invalid YAML') from error
    if not isinstance(front, dict):
        raise WorkflowError('frontmatter: must be a mapping')
    return dict[object, object](front), ''.join(lines[end + 1 :]).strip()


def workflow_name(path: str, front: Mapping[object, object]) -> str:
    name = front.get('name')
    if name is None:
        name = PurePosixPath(path).stem
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        raise WorkflowError('name: invalid name')
    return name


def parse_workflow(path: str, text: str, max_steps: int) -> Workflow:
    front, guidance = split_frontmatter(text)
    steps = front.get('steps')
    if isinstance(steps, list) and len(steps) > max_steps:
        raise WorkflowError(f'steps: {len(steps)} steps, limit is {max_steps}')
    try:
        parsed = WorkflowFront.model_validate(front, strict=False)
    except ValidationError as error:
        raise WorkflowError(
            *(
                f'{_path(item["loc"])}: '
                + ('unknown key' if item['type'] == 'extra_forbidden' else item['msg'])
                for item in error.errors(include_input=False, include_url=False)
            ),
        ) from error
    if problems := tuple(_problems(parsed)):
        raise WorkflowError(*problems)
    return Workflow(
        name=workflow_name(path, front),
        description=parsed.description,
        inputs=parsed.inputs,
        steps=parsed.steps,
        guidance=guidance,
    )


def _path(location: Sequence[int | str]) -> str:
    return ''.join(
        f'[{part}]' if isinstance(part, int) else f'.{part}' for part in location
    ).removeprefix('.')


def _duplicates(values: Sequence[str]) -> Iterator[tuple[int, str]]:
    return (
        (index, value) for index, value in enumerate(values) if value in values[:index]
    )


def _problems(front: WorkflowFront) -> Iterator[str]:
    ids = [step.id for step in front.steps]
    inputs = {INPUT, *front.inputs}
    if len(front.inputs) > 1 and INPUT in front.inputs:
        yield (
            f'inputs[{front.inputs.index(INPUT)}]: {INPUT!r} already means the whole text'
        )
    for index, name in _duplicates(front.inputs):
        yield f'inputs[{index}]: duplicate input {name!r}'
    for index, name in _duplicates(ids):
        yield f'steps[{index}].id: duplicate step id {name!r}'
    if not front.steps:
        yield 'steps: at least one step is required'
    unknown = False
    for index, step in enumerate(front.steps):
        base = f'steps[{index}]'
        if len(step.task.encode()) > _MAX_TASK:
            yield f'{base}.task: larger than {_MAX_TASK} bytes'
        if step.id in inputs:
            yield f'{base}.id: {step.id!r} is an input name'
        for position, name in enumerate(step.needs):
            if name not in ids:
                unknown = True
                yield f'{base}.needs[{position}]: unknown step {name!r}'
        for position, name in _duplicates(step.needs):
            yield f'{base}.needs[{position}]: duplicate reference {name!r}'
        for position, name in _duplicates(step.tools):
            yield f'{base}.tools[{position}]: duplicate tool {name!r}'
        for name in _placeholders(step):
            if name in inputs or name in step.needs:
                continue
            if name in ids:
                yield f'{base}.task: {{{{{name}}}}} needs {name!r} in {base}.needs'
            else:
                yield f'{base}.task: unknown placeholder {{{{{name}}}}}'
    if not unknown:
        try:
            TopologicalSorter({step.id: step.needs for step in front.steps}).prepare()
        except CycleError as error:
            cycle = [str(name) for name in error.args[1]]
            yield f'steps: cycle {" -> ".join(reversed(cycle))}'


def _placeholders(step: WorkflowStep) -> tuple[str, ...]:
    return tuple(
        dict.fromkeys(match[1].strip() for match in _PLACEHOLDER.finditer(step.task)),
    )


def render_task(step: WorkflowStep, values: Mapping[str, str]) -> str:
    # NOTE: sized first, since a repeated placeholder can multiply a large value
    names = Counter(name.strip() for name in _PLACEHOLDER.findall(step.task))
    size = len(_PLACEHOLDER.sub('', step.task).encode()) + sum(
        count * len(values[name].encode()) for name, count in names.items()
    )
    _limit_size('task', size, _MAX_RENDERED)
    # NOTE: one pass over the task as written, so a value is never searched again
    return _PLACEHOLDER.sub(lambda match: values[match[1].strip()], step.task)


def bind_inputs(workflow: Workflow, arguments: str) -> dict[str, str]:
    text = arguments.strip()
    _limit(INPUT, text, _MAX_INPUT)
    if not workflow.inputs:
        if text and not any(INPUT in _placeholders(step) for step in workflow.steps):
            raise WorkflowError('input: this workflow takes no input')
        return {INPUT: text}
    found = (
        {workflow.inputs[0]: text}
        if len(workflow.inputs) == 1
        else _named(workflow.inputs, text)
    )
    if missing := [name for name in workflow.inputs if not found.get(name)]:
        raise WorkflowError(f'input: missing {", ".join(missing)}')
    return {INPUT: text, **found}


def _named(names: Sequence[str], text: str) -> dict[str, str]:
    marks = list(re.finditer(rf'(?:^|(?<=\s))({"|".join(names)})=', text))
    if text[: marks[0].start() if marks else None].strip():
        raise WorkflowError(
            'input: expected ' + ' '.join(f'{name}=...' for name in names),
        )
    found = dict[str, str]()
    for index, mark in enumerate(marks):
        if mark[1] in found:
            raise WorkflowError(f'input: duplicate {mark[1]}')
        end = marks[index + 1].start() if index + 1 < len(marks) else None
        found[mark[1]] = text[mark.end() : end].strip()
    return found
