"""How the runs of one task carry on from each other, through the product's own container."""

import asyncio
from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from pydantic import JsonValue
from sqlalchemy import func, select

from app.contracts.runs import RunClaim, RunControlContract, WorkerToolsContract
from app.features.conversations.contracts import ConversationServiceContract
from app.features.conversations.sources.sqlalchemy import EventRecord
from app.features.runs.entities import ClaimedAttempt
from app.features.runs.sources.sqlalchemy import AgentRunRecord
from tests.integration.app.features.tasks.test_tasks_pg import (
    EXECUTOR,
    Chat,
    chat,
)

__all__ = ['chat']

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures('_migrated')]


async def _queue(chat: Chat, task: UUID, prompt: str, **extra: JsonValue) -> str:
    return await chat.say(
        (
            'runs',
            {
                'action': 'create',
                'kind': 'build',
                'prompt': prompt,
                'task': str(task),
                **extra,
            },
        ),
    )


async def _claim(chat: Chat) -> ClaimedAttempt:
    # NOTE: the chat hears of the last run in the background, which can hold it for a moment
    claimed = await chat.runs.claim('box', [EXECUTOR], 10)
    assert claimed is not None
    return claimed


def _payload(claimed: ClaimedAttempt) -> dict[str, JsonValue]:
    assert isinstance(claimed.run.payload, dict)
    return claimed.run.payload


async def _end(chat: Chat, claimed: ClaimedAttempt, session: str) -> None:
    await chat.runs.report(
        claimed.attempt.id,
        claimed.token,
        'succeeded',
        output={'text': f'Did {session}', 'session': session},
    )


async def _reply(
    chat: Chat,
    run: UUID,
    text: str = 'Now add the tests',
    *,
    account: UUID | None = None,
    message: str = '77',
) -> bool:
    return await chat.container.resolve(RunControlContract).follow_up(
        'assistant',
        chat.name,
        run,
        text,
        account=account or chat.account,
        message_id=message,
    )


async def _count(chat: Chat) -> int:
    """The chat's runs beside its turns."""
    async with chat.database.session() as session:
        return (
            await session.scalar(
                select(func.count())
                .select_from(AgentRunRecord)
                .where(
                    AgentRunRecord.kind == 'build',
                    AgentRunRecord.origin_scope['chat'].as_string() == chat.name,
                ),
            )
            or 0
        )


async def test_the_next_run_of_a_task_continues_the_last_one(chat: Chat) -> None:
    task = await chat.make()
    assert 'continues' in await _queue(chat, task.id, 'Write the script')
    first = await _claim(chat)
    assert first.run.workspace_key == f'task:{task.id}'
    assert first.run.session_mode == 'shared'
    assert _payload(first)['session'] is None

    # NOTE: a second run of the task waits for the first, whose files it goes on with
    await _queue(chat, task.id, 'Fix the script')
    assert await chat.runs.claim('box', [EXECUTOR], 0) is None
    await _end(chat, first, 's-1')

    second = await _claim(chat)
    assert second.run.workspace_key == first.run.workspace_key
    assert _payload(second)['session'] == 's-1'
    assert 'Fix the script' in str(_payload(second)['prompt'])
    await _end(chat, second, 's-2')

    await _queue(chat, task.id, 'Ship the script')
    assert _payload(await _claim(chat))['session'] == 's-2'


async def test_a_fresh_run_of_a_task_works_beside_the_others(chat: Chat) -> None:
    task = await chat.make()
    await _queue(chat, task.id, 'Write the script')
    first = await _claim(chat)
    assert 'continues' not in await _queue(chat, task.id, 'Look around', fresh=True)
    beside = await _claim(chat)
    assert beside.run.workspace_key == f'run:{beside.run.id}'
    assert beside.run.session_mode == 'isolated'
    await _end(chat, first, 's-1')
    await _end(chat, beside, 's-beside')

    # NOTE: the workspace of a fresh run is gone once it ends, and its session with it
    await _queue(chat, task.id, 'Fix the script')
    assert _payload(await _claim(chat))['session'] == 's-1'


async def test_a_run_without_a_task_stays_on_its_own(chat: Chat) -> None:
    await chat.say(('runs', {'action': 'create', 'kind': 'build', 'prompt': 'Look'}))
    claimed = await _claim(chat)
    assert claimed.run.workspace_key == f'run:{claimed.run.id}'
    await _end(chat, claimed, 's-1')
    assert not await _reply(chat, claimed.run.id)
    assert await _count(chat) == 1


async def test_a_run_queued_by_the_tasks_own_run_does_not_wait_for_it(
    chat: Chat,
) -> None:
    task = await chat.make()
    await _queue(chat, task.id, 'Write the script')
    parent = await _claim(chat)
    told = await chat.container.resolve(WorkerToolsContract).call(
        chat.origin(RunClaim(run=parent.run.id, number=parent.run.claim)),
        'runs',
        {'action': 'create', 'kind': 'build', 'prompt': 'Help', 'task': str(task.id)},
    )
    assert 'Queued run' in told
    child = await _claim(chat)
    assert child.run.workspace_key == f'run:{child.run.id}'


async def test_a_lost_session_starts_over_in_the_same_workspace(chat: Chat) -> None:
    task = await chat.make()
    await _queue(chat, task.id, 'Write the script')
    await _end(chat, await _claim(chat), 's-1')
    await _queue(chat, task.id, 'Fix the script')
    second = await _claim(chat)
    assert _payload(second)['session'] == 's-1'
    await chat.runs.report(
        second.attempt.id,
        second.token,
        'failed',
        error='No such session',
        reason='session_lost',
    )
    again = await _claim(chat)
    assert again.run.id == second.run.id
    assert again.run.workspace_key == second.run.workspace_key
    assert _payload(again)['session'] is None
    assert 'Did s-1' in str(_payload(again)['prompt'])
    await _end(chat, again, 's-2')

    await _queue(chat, task.id, 'Ship the script')
    assert _payload(await _claim(chat))['session'] == 's-2'


async def test_a_reply_to_an_ended_run_carries_its_task_on(chat: Chat) -> None:
    task = await chat.make()
    await _queue(chat, task.id, 'Write the script', notify='none')
    first = await _claim(chat)
    # NOTE: while the run goes on, a reply is for it
    assert not await _reply(chat, first.run.id)
    await _end(chat, first, 's-1')

    assert await _reply(chat, first.run.id)
    # NOTE: Telegram may hand the same message over twice
    assert await _reply(chat, first.run.id)
    assert await _count(chat) == 2
    second = await _claim(chat)
    assert (second.run.kind, second.run.executors) == ('build', first.run.executors)
    assert second.run.notify == 'finish'
    assert second.run.workspace_key == first.run.workspace_key
    assert _payload(second)['session'] == 's-1'
    assert str(_payload(second)['prompt']).count('Now add the tests') == 1
    origin = second.run.origin_scope
    assert origin is not None
    assert (origin.account, origin.message_id) == (chat.name, '77')
    assert origin.run_id is None
    async with chat.database.session() as session:
        said = await session.scalars(
            select(EventRecord.body['text'].as_string()).where(
                EventRecord.agent_run_id == second.run.id,
                EventRecord.kind == 'steer',
            ),
        )
        assert list(said) == ['Now add the tests']
    await _end(chat, second, 's-2')

    # NOTE: the reply covers more of the chat than the turn that queues the next one
    await _queue(chat, task.id, 'Ship the script')
    assert _payload(await _claim(chat))['session'] == 's-2'


async def test_a_postponed_run_continues_a_session_that_read_further(
    chat: Chat,
) -> None:
    task = await chat.make()
    await _queue(chat, task.id, 'Write the script')
    first = await _claim(chat)
    await _end(chat, first, 's-1')
    later = chat.clock.now() + timedelta(hours=1)
    await _queue(chat, task.id, 'Ship the script', not_before=later.isoformat())
    assert await _reply(chat, first.run.id)
    await _end(chat, await _claim(chat), 's-2')

    chat.clock.advance(timedelta(hours=1))
    postponed = await _claim(chat)
    assert 'Ship the script' in str(_payload(postponed)['prompt'])
    assert _payload(postponed)['session'] == 's-2'


async def test_a_reply_after_a_new_conversation_still_continues(chat: Chat) -> None:
    task = await chat.make()
    await _queue(chat, task.id, 'Write the script', notify='none')
    first = await _claim(chat)
    await _end(chat, first, 's-1')
    await chat.container.resolve(ConversationServiceContract).reset(
        'assistant',
        chat.name,
    )
    assert await _reply(chat, first.run.id)
    second = await _claim(chat)
    assert second.run.workspace_key == first.run.workspace_key
    assert _payload(second)['session'] == 's-1'


async def test_a_failed_run_can_be_continued(chat: Chat) -> None:
    task = await chat.make()
    await _queue(chat, task.id, 'Write the script')
    first = await _claim(chat)
    await chat.runs.report(first.attempt.id, first.token, 'failed', error='Broke')
    assert await _reply(chat, first.run.id)
    second = await _claim(chat)
    assert second.run.workspace_key == first.run.workspace_key
    assert _payload(second)['session'] is None


async def test_only_the_person_of_an_open_task_continues_it(chat: Chat) -> None:
    task = await chat.make()
    await _queue(chat, task.id, 'Write the script')
    first = await _claim(chat)
    await _end(chat, first, 's-1')
    assert not await _reply(chat, first.run.id, account=uuid4())
    await chat.tasks.cancel(chat.origin(chat.person), task.id, 'No longer needed')
    assert not await _reply(chat, first.run.id)
    assert not await _reply(chat, uuid4())
    assert await _count(chat) == 1


async def test_two_runners_never_share_the_workspace_of_a_task(chat: Chat) -> None:
    task = await chat.make()
    await _queue(chat, task.id, 'Write the script', notify='none')
    # NOTE: /new gives the second run another conversation, but not another workspace
    await chat.container.resolve(ConversationServiceContract).reset(
        'assistant',
        chat.name,
    )
    await _queue(chat, task.id, 'Fix the script')
    first, *others = [
        claimed
        for claimed in await asyncio.gather(
            *(chat.runs.claim('box', [EXECUTOR], 1) for _ in range(4)),
        )
        if claimed is not None
    ]
    assert others == []
    await _end(chat, first, 's-1')
    assert _payload(await _claim(chat))['session'] == 's-1'
