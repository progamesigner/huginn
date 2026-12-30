import asyncio
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from app.contracts.runs import RunOrigin
from app.features.conversations.sources.sqlalchemy import EventRecord
from app.features.runs.repositories.repository import RunRepository
from lib.guid import GUIDManager

from .test_run_queue_pg import Memory, _harness, _rpc

pytestmark = pytest.mark.integration


@pytest.mark.usefixtures('_migrated')
@pytest.mark.parametrize('cancel', [False, True])
async def test_runner_speaker_has_no_borrowed_tools_or_independent_delivery(
    database_url: str,
    cancel: bool,
) -> None:
    executor = f'workstation/codex/{uuid4().hex}'
    origin = RunOrigin(
        agent='crew',
        actor='group',
        channel='room',
        chat='42',
        discussion=True,
    )
    async with _harness(database_url, Memory()) as h:
        task = asyncio.create_task(
            h.turns.run(
                origin,
                (executor,),
                'visible proposal',
                instructions='review',
                resume=False,
                timeout_s=60,
                claim_timeout_s=15,
                isolated=True,
                group=True,
            ),
        )
        claim = (await h.claim(executor, wait=10)).json()
        run, token = claim['run'], claim['token']
        assert run['payload']['prompt'] == 'visible proposal'
        assert run['payload']['session'] is None
        assert run['workspace_key'] == f'run:{run["id"]}'
        assert run['max_attempts'] == 1
        assert not run['inputs']
        async with h.database.session() as session:
            repository = RunRepository(session, GUIDManager())
            assert await repository.event_credential(token, datetime.now(UTC)) is None
        assert (await _rpc(h.client, token, 'tools/list', {}))['tools'] == []
        for name in ('notify_user', 'schedules', 'runs', 'recall_memory_notes'):
            result = await _rpc(
                h.client,
                token,
                'tools/call',
                {'name': name, 'arguments': {'text': 'draft'}},
            )
            assert result['isError']
        if cancel:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert (await h.state(UUID(run['id'])))[0] == 'cancelled'
        else:
            await h.report(
                claim['attempt']['id'],
                token,
                status='succeeded',
                output={'text': 'reviewed'},
            )
            assert (await asyncio.wait_for(task, 10)).text == 'reviewed'
        assert not h.notes.sent
        async with h.database.session() as session:
            assert (
                await session.scalar(
                    select(EventRecord.id).where(
                        EventRecord.agent_run_id == UUID(run['id']),
                    ),
                )
                is None
            )
