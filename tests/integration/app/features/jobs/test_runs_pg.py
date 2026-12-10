import asyncio
from datetime import timedelta

import pytest
from sqlalchemy import func

from tests.integration.app.features.jobs.test_jobs_pg import _EXECUTORS, _WEB, _harness

pytestmark = pytest.mark.integration

_ALICE = {**_WEB, 'X-Huginn-User': 'alice'}


@pytest.mark.usefixtures('_migrated')
async def test_a_run_carries_the_workspace_its_session_mode_names(
    database_url: str,
) -> None:
    executor = _EXECUTORS[20]
    async with _harness(database_url) as h:
        spec = {'kind': 'dev', 'executors': [executor], 'conversation': 'c1'}
        shared = [
            (await h.client.post('/v1/runs', headers=_ALICE, json=spec)).json()
            for _ in range(2)
        ]
        isolated = [
            (
                await h.client.post(
                    '/v1/runs',
                    headers=_ALICE,
                    json={**spec, 'session': 'isolated'},
                )
            ).json()
            for _ in range(2)
        ]
        alone = (
            await h.client.post(
                '/v1/runs',
                headers=_ALICE,
                json={'kind': 'dev', 'executors': [executor]},
            )
        ).json()

        assert shared[0]['session_mode'] == 'shared'
        assert shared[0]['workspace_key'].startswith('conv:')
        assert shared[0]['workspace_key'] == shared[1]['workspace_key']
        assert [run['workspace_key'] for run in isolated] == [
            f'run:{run["id"]}' for run in isolated
        ]
        assert alone['workspace_key'] == f'run:{alone["id"]}'

        claimed = (await h.claim(executor)).json()
        assert claimed['run']['workspace_key'] == shared[0]['workspace_key']
        assert claimed['attempt']['run_id'] == shared[0]['id']


@pytest.mark.usefixtures('_migrated')
async def test_two_runners_racing_for_one_run_get_one_attempt(
    database_url: str,
) -> None:
    executor = _EXECUTORS[21]
    async with _harness(database_url) as h:
        run = await h.create(executor)
        answers = await asyncio.gather(*(h.claim(executor) for _ in range(4)))

        codes = sorted(answer.status_code for answer in answers)
        assert codes == [201, 204, 204, 204]
        winner = next(answer.json() for answer in answers if answer.status_code == 201)
        assert winner['run']['id'] == str(run.id)

        await h.overdue(run.id, lease_until=func.now() - timedelta(seconds=1))
        again = (await h.claim(executor)).json()
        assert again['run']['workspace_key'] == winner['run']['workspace_key']
        assert again['attempt']['number'] == 2
