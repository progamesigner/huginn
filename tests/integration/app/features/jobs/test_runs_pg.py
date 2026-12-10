import asyncio
from datetime import timedelta

import pytest
from sqlalchemy import func

from app.features.agents.entities import TurnScope
from app.features.tools.jobs.config import JobsToolConfig
from app.features.tools.jobs.tool import JobsParams, build_jobs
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


@pytest.mark.usefixtures('_migrated')
async def test_steers_reach_the_runner_in_order_until_it_acks_them(
    database_url: str,
) -> None:
    executor = _EXECUTORS[22]
    async with _harness(database_url) as h:
        spec = {'kind': 'dev', 'executors': [executor], 'conversation': 'c2'}
        run = (await h.client.post('/v1/runs', headers=_ALICE, json=spec)).json()
        steer = f'/v1/runs/{run["id"]}/steer'
        early = await h.client.post(steer, headers=_ALICE, json={'text': 'use pg 18'})
        assert early.status_code == 201

        claimed = (await h.claim(executor)).json()
        attempt, token = claimed['attempt']['id'], claimed['token']
        await h.client.post(steer, headers=_ALICE, json={'text': 'skip the docs'})
        stranger = {**_WEB, 'X-Huginn-User': 'bob'}
        refused = await h.client.post(steer, headers=stranger, json={'text': 'stop'})
        assert refused.status_code == 404

        first = (await h.renew(attempt, token)).json()
        # NOTE: the answer to that renewal got lost, so the runner asks again
        resent = (await h.renew(attempt, token)).json()
        texts = [item['text'] for item in first['steers']]
        assert texts == ['use pg 18', 'skip the docs']
        assert resent['steers'] == first['steers']

        acked = await h.client.put(
            f'/v1/attempts/{attempt}/lease',
            headers={'Authorization': f'Bearer {token}'},
            json={'consumed': [first['steers'][0]['id']]},
        )
        assert [item['text'] for item in acked.json()['steers']] == ['skip the docs']

        await h.create(executor)
        other_claim = (await h.claim(executor)).json()
        forged = await h.client.put(
            f'/v1/attempts/{other_claim["attempt"]["id"]}/lease',
            headers={'Authorization': f'Bearer {other_claim["token"]}'},
            json={'consumed': [first['steers'][1]['id']]},
        )
        assert forged.json()['steers'] == []
        still = (await h.renew(attempt, token)).json()
        assert [item['text'] for item in still['steers']] == ['skip the docs']

        await h.report(attempt, token, status='succeeded')
        late = await h.client.post(steer, headers=_ALICE, json={'text': 'too late'})
        assert late.status_code == 409


@pytest.mark.usefixtures('_migrated')
async def test_an_agent_steers_a_job_from_its_chat(database_url: str) -> None:
    executor = _EXECUTORS[23]
    async with _harness(database_url) as h:
        scope = TurnScope(actor='u', agent='scout', channel='doraemon', chat='s1')
        config = JobsToolConfig(kind='jobs', executors=(executor,))
        tool = build_jobs(h.jobs, config, scope)
        queued = await tool.run(JobsParams(action='create', kind='dev', prompt='go'))
        run = queued.split()[2]

        answer = await tool.run(JobsParams(action='steer', id=run, prompt='also lint'))
        assert answer == 'The remote agent gets that before its next step.'
        claimed = (await h.claim(executor)).json()
        lease = (await h.renew(claimed['attempt']['id'], claimed['token'])).json()
        assert [item['text'] for item in lease['steers']] == ['also lint']

        elsewhere = TurnScope(actor='u', agent='scout', channel='doraemon', chat='s2')
        intruder = build_jobs(h.jobs, config, elsewhere)
        denied = await intruder.run(JobsParams(action='steer', id=run, prompt='x'))
        assert denied.startswith('The jobs tool could not do that')
