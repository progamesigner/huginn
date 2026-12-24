import json
from datetime import datetime
from unittest.mock import MagicMock
from uuid import UUID

import pytest
from pydantic import JsonValue

from app.features.agents.entities import TurnScope
from app.features.tasks.contracts import TaskServiceContract
from app.features.tasks.exceptions import TaskConflictError
from app.features.tools.tasks.tool import TasksParams, TasksTool
from tests.unit.app.features.tasks.test_task_texts import NOW, make_task

ID = str(UUID(int=1))
NEW = dict[str, JsonValue]({'title': 't', 'goal': 'g', 'done_when': 'd'})


@pytest.fixture
def service() -> MagicMock:
    return MagicMock(spec=TaskServiceContract)


async def _run(service: MagicMock, **params: JsonValue) -> str:
    turn = TurnScope(actor='u', agent='scout', channel='tg', chat='42')
    return await TasksTool(service, turn).run(TasksParams.model_validate(params))


@pytest.mark.parametrize(
    ('params', 'told'),
    [
        ({'action': 'create', 'title': 't'}, 'goal'),
        ({'action': 'get'}, 'needs the id'),
        ({'action': 'update', 'id': ID}, 'at least one field'),
        ({'action': 'complete', 'id': ID}, 'result as summary'),
    ],
)
async def test_a_call_that_lacks_something_is_told_what(
    service: MagicMock,
    params: dict[str, JsonValue],
    told: str,
) -> None:
    assert told in await _run(service, **params)
    assert not service.mock_calls


@pytest.mark.parametrize(
    ('state', 'check', 'told'),
    [
        ('waiting', None, 'give it a schedule'),
        ('waiting', NOW, None),
        ('suggested', None, 'until they accept'),
        ('working', None, None),
    ],
)
async def test_a_new_task_comes_with_what_to_do_next(
    service: MagicMock,
    state: str,
    check: datetime | None,
    told: str | None,
) -> None:
    service.create.return_value = make_task(state=state, next_check_at=check)
    answer = json.loads(await _run(service, action='create', **NEW))
    assert answer['task']['id'] == ID
    assert 'account_id' not in answer['task']
    assert told in answer['instruction'] if told else 'instruction' not in answer


async def test_a_refusal_reaches_the_model_in_words(service: MagicMock) -> None:
    service.answer.side_effect = TaskConflictError('Nothing waits for an answer.')
    answer = await _run(service, action='accept', id=ID)
    assert answer.endswith('Nothing waits for an answer.')
    assert service.answer.call_args.kwargs == {'approved': True}


async def test_the_digest_of_a_person_without_an_account_cannot_be_changed(
    service: MagicMock,
) -> None:
    told = await _run(service, action='digest', digest_at='08:00')
    assert 'no linked account' in told
    assert not service.mock_calls
