import json
import tracemalloc

import pytest

from app.features.workflows.documents import (
    bind_inputs,
    parse_workflow,
    render_task,
)
from app.features.workflows.exceptions import WorkflowError

VALID = """---
name: digest
description: Research and summarize
steps:
- id: search
  agent: researcher
  task: Search for {{input}}
- id: write
  agent: writer
  needs: [search]
  task: |
    Summarize {{ search }}
---
Answer in Traditional Chinese. Keep {{search}} here as written.
"""


def flow(*steps: dict[str, object], **front: object) -> str:
    # JSON is YAML, so a document can be built from plain values.
    return (
        '---\n'
        + json.dumps({'description': 'Test', 'steps': list(steps), **front})
        + '\n---\nguidance'
    )


def step(id: str, task: str = 'work', **fields: object) -> dict[str, object]:
    return {'id': id, 'agent': 'worker', 'task': task, **fields}


def problems(text: str, max_steps: int = 5) -> list[str]:
    with pytest.raises(WorkflowError) as caught:
        parse_workflow('flows/test.md', text, max_steps)
    return list(caught.value.problems)


def test_a_valid_file_keeps_its_steps_and_shared_guidance() -> None:
    workflow = parse_workflow('flows/other.md', VALID, 5)
    assert workflow.name == 'digest'
    assert workflow.description == 'Research and summarize'
    assert [item.id for item in workflow.steps] == ['search', 'write']
    assert workflow.steps[1].needs == ('search',)
    assert workflow.steps[1].tools == ()
    assert workflow.guidance == (
        'Answer in Traditional Chinese. Keep {{search}} here as written.'
    )


def test_the_file_name_names_a_workflow_without_a_name() -> None:
    assert parse_workflow('flows/test.md', flow(step('a')), 5).name == 'test'


@pytest.mark.parametrize(
    ('text', 'expected'),
    [
        (flow(step('a'), timeout=9000), ['timeout: unknown key']),
        (flow(step('a'), max_steps=99), ['max_steps: unknown key']),
        (flow(step('a', model='x')), ['steps[0].model: unknown key']),
        (
            flow(step('a', tools=['x', 'x'])),
            ["steps[0].tools[1]: duplicate tool 'x'"],
        ),
        (flow(step('a'), step('a')), ["steps[1].id: duplicate step id 'a'"]),
        (
            flow(step('a', needs=['ghost'])),
            ["steps[0].needs[0]: unknown step 'ghost'"],
        ),
        (
            flow(step('a'), step('b', needs=['a', 'a'])),
            ["steps[1].needs[1]: duplicate reference 'a'"],
        ),
        (
            flow(step('a', needs=['b']), step('b', needs=['a'])),
            ['steps: cycle a -> b -> a'],
        ),
        (flow(step('a', needs=['a'])), ['steps: cycle a -> a']),
        (
            flow(step('a'), step('b', 'use {{a}}')),
            ["steps[1].task: {{a}} needs 'a' in steps[1].needs"],
        ),
        (
            flow(step('a', 'use {{env.HOME}}')),
            ['steps[0].task: unknown placeholder {{env.HOME}}'],
        ),
        (flow(step('input')), ["steps[0].id: 'input' is an input name"]),
        (
            flow(step('topic'), inputs=['topic']),
            ["steps[0].id: 'topic' is an input name"],
        ),
        (
            flow(step('a'), inputs=['x', 'x']),
            ["inputs[1]: duplicate input 'x'"],
        ),
        (
            flow(step('a'), inputs=['input', 'x']),
            ["inputs[0]: 'input' already means the whole text"],
        ),
        (flow(*(step(f's{n}') for n in range(6))), ['steps: 6 steps, limit is 5']),
        ('no frontmatter', ['frontmatter: missing']),
        ('---\ndescription: x\n', ['frontmatter: not closed']),
        ('---\n{\n---\n', ['frontmatter: invalid YAML']),
        ('---\n- a\n---\n', ['frontmatter: must be a mapping']),
        (flow(step('a'), name='a b'), ['name: invalid name']),
    ],
)
def test_strict_validation_names_the_field(text: str, expected: list[str]) -> None:
    assert problems(text) == expected


def test_missing_and_mistyped_fields_are_all_reported() -> None:
    found = problems('---\nsteps:\n- {id: 1, agent: a}\n---\n')
    assert [item.partition(':')[0] for item in found] == [
        'description',
        'steps[0].id',
        'steps[0].task',
    ]
    assert problems('---\ndescription: x\nsteps: []\n---\n')[0].startswith('steps:')


def test_a_long_report_is_shortened() -> None:
    error = WorkflowError(*(f'p{n}' for n in range(8)))
    assert str(error) == 'p0; p1; p2; p3; p4; and 3 more'


def test_placeholders_are_replaced_once_as_plain_text() -> None:
    workflow = parse_workflow(
        'flows/test.md',
        flow(step('a'), step('b', '{{a}} / {{ input }} / {{a}}', needs=['a'])),
        5,
    )
    assert (
        render_task(workflow.steps[1], {'a': '{{input}} \\1', 'input': '{{a}}'})
        == '{{input}} \\1 / {{a}} / {{input}} \\1'
    )


def test_an_oversized_task_is_refused_before_it_is_filled_in() -> None:
    task = 'é{{input}}' * 512
    workflow = parse_workflow('flows/test.md', flow(step('a', task)), 5)
    fits = {'input': 'é' * 255}
    assert len(render_task(workflow.steps[0], fits).encode()) == 256 * 1024

    tracemalloc.start()
    try:
        for value in ('é' * 255 + 'x', 'x' * 20_000):
            with pytest.raises(WorkflowError, match='task: larger than 262144 bytes'):
                render_task(workflow.steps[0], {'input': value})
        assert tracemalloc.get_traced_memory()[1] < 256 * 1024
    finally:
        tracemalloc.stop()


def test_input_is_the_whole_text_and_optional_until_declared() -> None:
    free = parse_workflow('flows/test.md', flow(step('a', '{{input}}')), 5)
    assert bind_inputs(free, ' cats and dogs ') == {'input': 'cats and dogs'}
    assert bind_inputs(free, '') == {'input': ''}

    one = parse_workflow(
        'flows/test.md',
        flow(step('a', '{{topic}}'), inputs=['topic']),
        5,
    )
    assert bind_inputs(one, 'cats')['topic'] == 'cats'
    with pytest.raises(WorkflowError, match='input: missing topic'):
        bind_inputs(one, ' ')


def test_text_for_a_workflow_that_takes_none_is_refused() -> None:
    workflow = parse_workflow('flows/test.md', flow(step('a')), 5)
    assert bind_inputs(workflow, '') == {'input': ''}
    with pytest.raises(WorkflowError, match='input: this workflow takes no input'):
        bind_inputs(workflow, 'cats')


def test_several_inputs_are_given_by_name() -> None:
    workflow = parse_workflow(
        'flows/test.md',
        flow(step('a', '{{city}} {{days}}'), inputs=['city', 'days']),
        5,
    )
    text = 'days=3 city=New Taipei, a=b'
    assert bind_inputs(workflow, text) == {
        'input': text,
        'city': 'New Taipei, a=b',
        'days': '3',
    }
    for given, reason in (
        ('days=3', 'missing city'),
        ('Taipei days=3', 'expected city=... days=...'),
        ('city=a city=b days=3', 'duplicate city'),
    ):
        with pytest.raises(WorkflowError, match=reason):
            bind_inputs(workflow, given)


def test_sizes_are_limited() -> None:
    def sized(front: int, body: int) -> str:
        head = '---\n' + json.dumps({'description': 'd', 'steps': [step('a')]}) + '\n#'
        head += 'x' * (front - len(head) - 1) + '\n'
        return head + '---\n' + 'é' * ((body - len(head) - 4) // 2)

    parse_workflow('flows/test.md', sized(16_000, 65_000), 5)
    assert problems(sized(17_000, 20_000)) == [
        'frontmatter: larger than 16384 bytes',
    ]
    assert problems(sized(1_000, 65_600)) == ['file: larger than 65536 bytes']
    assert problems(flow(step('a', 'x' * 8193))) == [
        'steps[0].task: larger than 8192 bytes',
    ]

    workflow = parse_workflow('flows/test.md', flow(step('a', '{{input}}')), 5)
    bind_inputs(workflow, 'é' * 8192)
    with pytest.raises(WorkflowError, match='input: larger than 16384 bytes'):
        bind_inputs(workflow, 'é' * 8193)
