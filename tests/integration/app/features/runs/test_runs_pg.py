import asyncio
import contextlib
import json
from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from hashlib import sha256
from typing import Any
from uuid import UUID, uuid4

import httpx2
import pytest
from sqlalchemy import func, select, update

from app.contracts.runs import (
    ANCHOR,
    DelegatedTurn,
    DelegatedTurnError,
    RunCheckpoint,
    RunFile,
    RunFrame,
    RunnerUnavailableError,
    RunOrigin,
    RunSteer,
)
from app.core.channels import user_channel_prefix
from app.features.agents.entities import TurnScope
from app.features.conversations.providers import lock_chats
from app.features.identities.sources.sqlalchemy import UserRecord
from app.features.messages.runs import RunStream
from app.features.messages.store import RedisReplayStore
from app.features.runs import services
from app.features.runs.entities import ADMIN, Run, RunDetail, RunScope, RunSpec
from app.features.runs.exceptions import RunConflictError, RunNotFoundError
from app.features.runs.locals import LocalRuns
from app.features.runs.services import CANCEL, RunService
from app.features.runs.sources.sqlalchemy import AgentRunRecord, AgentRunSteerRecord
from app.features.runs.turns import TurnDelegate
from app.features.tools.runs.config import RunsToolConfig
from app.features.tools.runs.tool import RunsParams, build_runs
from lib.guid import GUIDManager
from lib.redis import RedisManager
from tests.helpers.clock import FakeClock
from tests.integration.app.features.runs.test_run_queue_pg import (
    _EXECUTORS,
    _WEB,
    Harness,
    _harness,
)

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
        steer = f'/v1/runs/{run["id"]}/steers'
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
async def test_an_agent_steers_a_run_from_its_chat(database_url: str) -> None:
    executor = _EXECUTORS[23]
    async with _harness(database_url) as h:
        scope = TurnScope(actor='u', agent='scout', channel='doraemon', chat='s1')
        config = RunsToolConfig(kind='runs', executors=(executor,))
        tool = build_runs(h.service, config, scope)
        queued = await tool.run(RunsParams(action='create', kind='dev', prompt='go'))
        run = queued.split()[2]

        answer = await tool.run(RunsParams(action='steer', id=run, prompt='also lint'))
        assert answer == 'The remote agent gets that before its next step.'
        claimed = (await h.claim(executor)).json()
        lease = (await h.renew(claimed['attempt']['id'], claimed['token'])).json()
        assert [item['text'] for item in lease['steers']] == ['also lint']

        elsewhere = TurnScope(actor='u', agent='scout', channel='doraemon', chat='s2')
        intruder = build_runs(h.service, config, elsewhere)
        denied = await intruder.run(RunsParams(action='steer', id=run, prompt='x'))
        assert denied.startswith('The runs tool could not do that')


@asynccontextmanager
async def _live(database_url: str, redis_url: str) -> AsyncGenerator[Live]:
    redis = RedisManager({None: redis_url})
    # NOTE: a little ahead, so runs the database stamps meanwhile are already due
    clock = FakeClock(datetime.now(UTC) + timedelta(seconds=5))
    try:
        async with _harness(database_url, redis=redis, clock=clock) as h:
            yield Live(h, clock)
    finally:
        await redis.dispose()


@dataclass
class Live:
    h: Harness
    clock: FakeClock

    def sync(self, run: Run) -> None:
        """Stand the clock where the database queued the run."""
        self.clock.instant = run.not_before

    async def fail(self, claimed: dict[str, Any], **body: object) -> dict[str, Any]:
        answer = await self.h.report(
            claimed['attempt']['id'],
            claimed['token'],
            status='failed',
            **body,
        )
        return answer.json()


@pytest.mark.usefixtures('_migrated')
async def test_the_next_executor_may_claim_once_the_first_waits_a_window(
    database_url: str,
    redis_url: str,
) -> None:
    first, second = _EXECUTORS[24], _EXECUTORS[25]
    async with _live(database_url, redis_url) as live:
        h = live.h
        run = await h.create(first, executors=(first, second), claim_timeout_s=45)
        live.sync(run)

        assert (await h.claim(second)).status_code == 204
        live.clock.advance(timedelta(seconds=44))
        assert (await h.claim(second)).status_code == 204
        live.clock.advance(timedelta(seconds=2))
        claimed = await h.claim(second)

        assert claimed.status_code == 201
        assert claimed.json()['run']['id'] == str(run.id)
        assert claimed.json()['attempt']['executor'] == second


@pytest.mark.usefixtures('_migrated')
async def test_claims_break_creation_time_ties_by_id(database_url: str) -> None:
    executor = _EXECUTORS[26]
    clock = FakeClock(datetime.now(UTC))
    async with _harness(database_url, clock=clock) as h:
        first = await h.create(executor)
        second = await h.create(executor)
        urgent = await h.create(executor, priority=1)
        assert first.created_at == second.created_at == urgent.created_at
        assert first.id < second.id < urgent.id

        # Move the oldest row behind its peers without changing its queue order.
        async with h.database.transaction() as session:
            await session.execute(
                update(AgentRunRecord)
                .where(AgentRunRecord.id == first.id)
                .values(prompt='updated'),
            )

        for run in (urgent, first, second):
            claimed = (await h.claim(executor)).json()
            assert claimed['run']['id'] == str(run.id)
            await h.report(
                claimed['attempt']['id'],
                claimed['token'],
                status='succeeded',
            )


@pytest.mark.usefixtures('_migrated')
async def test_a_rate_limited_executor_rests_for_every_run_until_it_recovers(
    database_url: str,
    redis_url: str,
) -> None:
    limited, spare, plain = _EXECUTORS[26], _EXECUTORS[27], _EXECUTORS[28]
    async with _live(database_url, redis_url) as live:
        h = live.h
        both = await h.create(limited, executors=(limited, spare))
        alone = await h.create(limited)
        live.sync(alone)

        claimed = (await h.claim(limited)).json()
        assert claimed['run']['id'] == str(both.id)
        outcome = await live.fail(
            claimed,
            error='usage limit',
            reason='rate_limited',
            retry_after=600,
        )
        assert outcome == {'attempt': 'failed', 'run': 'queued'}

        assert (await h.claim(limited)).status_code == 204
        handed = (await h.claim(spare)).json()
        assert handed['run']['id'] == str(both.id)
        assert handed['attempt']['executor'] == spare
        assert handed['run']['error'].startswith(f'{limited} is rate limited until')

        live.clock.advance(timedelta(seconds=601))
        recovered = (await h.claim(limited)).json()
        assert recovered['run']['id'] == str(alone.id)

        await h.create(plain)
        broken = (await h.claim(plain)).json()
        await live.fail(broken, error='tests failed', retry_after=60)
        await h.create(plain)
        assert (await h.claim(plain)).status_code == 201


@pytest.mark.usefixtures('_migrated')
async def test_a_rate_limit_without_a_time_rests_the_executor_five_minutes(
    database_url: str,
    redis_url: str,
) -> None:
    executor = _EXECUTORS[29]
    async with _live(database_url, redis_url) as live:
        h = live.h
        run = await h.create(executor, max_attempts=1)
        live.sync(run)
        outcome = await live.fail(
            (await h.claim(executor)).json(),
            reason='rate_limited',
        )
        assert outcome == {'attempt': 'failed', 'run': 'failed'}
        status, error, _ = await h.state(run.id)
        assert status == 'failed'
        assert error is not None
        assert error.startswith(f'{executor} is rate limited until')

        await h.create(executor)
        live.clock.advance(timedelta(seconds=299))
        assert (await h.claim(executor)).status_code == 204
        live.clock.advance(timedelta(seconds=2))
        assert (await h.claim(executor)).status_code == 201


@pytest.mark.usefixtures('_migrated')
async def test_resending_a_rate_limit_does_not_rest_the_executor_for_longer(
    database_url: str,
    redis_url: str,
) -> None:
    executor = _EXECUTORS[64]
    async with _live(database_url, redis_url) as live:
        h = live.h
        live.sync(await h.create(executor, max_attempts=1))
        claimed = (await h.claim(executor)).json()
        limit = {'reason': 'rate_limited', 'retry_after': 60}
        first = await live.fail(claimed, **limit)
        live.clock.advance(timedelta(seconds=50))
        assert await live.fail(claimed, **limit) == first

        await h.create(executor)
        live.clock.advance(timedelta(seconds=11))
        assert (await h.claim(executor)).status_code == 201


@pytest.mark.usefixtures('_migrated')
async def test_a_turn_moves_to_the_next_executor_when_the_first_is_rate_limited(
    database_url: str,
    redis_url: str,
) -> None:
    first, second = _EXECUTORS[30], _EXECUTORS[31]
    origin = RunOrigin(agent='scout', actor='u', channel='doraemon', chat='81')
    async with _live(database_url, redis_url) as live:
        h = live.h

        async def turn() -> DelegatedTurn:
            return await h.turns.run(
                origin,
                (first, second),
                'hello',
                instructions=None,
                resume=False,
                timeout_s=60,
                claim_timeout_s=45,
            )

        pending = asyncio.create_task(turn())
        claimed = (await h.claim(first, wait=30)).json()
        assert claimed['run']['payload']['sessions'] == {first: None, second: None}
        await live.fail(claimed, reason='rate_limited', retry_after=900)

        handed = (await h.claim(second, wait=30)).json()
        await h.report(
            handed['attempt']['id'],
            handed['token'],
            status='succeeded',
            output={'text': 'hi', 'session': 's9'},
        )
        answer = await asyncio.wait_for(pending, 10)
        assert (answer.text, answer.executor) == ('hi', second)

        await live.fail((await _rest(h, second)).json(), reason='rate_limited')
        with pytest.raises(RunnerUnavailableError) as raised:
            await turn()
        assert raised.value.retry_at is not None
        assert raised.value.retry_at > live.clock.now()


@pytest.mark.parametrize(
    ('reports', 'limited'),
    [
        ([{}], False),
        ([{'reason': 'rate_limited'}, {}], False),
        ([{'retry_after': 0}, {'reason': 'rate_limited'}], False),
        ([{'reason': 'rate_limited'}, {'reason': 'rate_limited'}], True),
    ],
)
@pytest.mark.usefixtures('_migrated')
async def test_only_a_turn_its_own_limits_ended_leaves_the_runner(
    database_url: str,
    redis_url: str,
    reports: list[dict[str, object]],
    *,
    limited: bool,
) -> None:
    executors = [f'workstation/codex/{uuid4().hex}' for _ in range(2)]
    origin = RunOrigin(agent='scout', actor='u', channel='doraemon', chat=uuid4().hex)
    async with _live(database_url, redis_url) as live:
        h = live.h
        others = []
        for executor in executors:
            await h.create(executor)
            others.append((await h.claim(executor)).json())
        pending = asyncio.create_task(
            h.turns.run(
                origin,
                executors,
                'hello',
                instructions=None,
                resume=False,
                timeout_s=60,
                claim_timeout_s=45,
            ),
        )
        for number, body in enumerate(reports):
            rested = number and reports[0].get('reason')
            claimed = (await h.claim(executors[1 if rested else 0], wait=30)).json()
            if number == len(reports) - 1:
                for other in others:
                    await live.fail(other, reason='rate_limited')
            await live.fail(claimed, **body)
        with pytest.raises(RunnerUnavailableError if limited else DelegatedTurnError):
            await asyncio.wait_for(pending, 10)


@pytest.mark.usefixtures('_migrated')
async def test_a_turn_limited_after_its_claim_window_still_hands_on(
    database_url: str,
    redis_url: str,
) -> None:
    first, second = _EXECUTORS[16], _EXECUTORS[17]
    origin = RunOrigin(agent='scout', actor='u', channel='doraemon', chat='94')
    async with _live(database_url, redis_url) as live:
        h = live.h
        pending = asyncio.create_task(
            h.turns.run(
                origin,
                (first, second),
                'hello',
                instructions=None,
                resume=False,
                timeout_s=600,
                claim_timeout_s=45,
            ),
        )
        claimed = (await h.claim(first, wait=30)).json()
        # NOTE: the first runner works well past the 105s both executors had to claim it
        for _ in range(3):
            live.clock.instant += timedelta(seconds=60)
            await h.renew(claimed['attempt']['id'], claimed['token'])
        await live.fail(claimed, reason='rate_limited')
        await h.service.sweep()

        handed = (await h.claim(second, wait=30)).json()
        assert handed['run']['id'] == claimed['run']['id']
        await h.report(
            handed['attempt']['id'],
            handed['token'],
            status='succeeded',
            output={'text': 'hi', 'session': 's9'},
        )
        answer = await asyncio.wait_for(pending, 10)
        assert (answer.text, answer.executor) == ('hi', second)


@pytest.mark.usefixtures('_migrated')
async def test_a_run_stream_carries_on_across_attempts_and_ends_with_the_run(
    database_url: str,
    redis_url: str,
) -> None:
    executor = _EXECUTORS[41]
    spec = {'kind': 'digest', 'executors': [executor], 'payload': {}, 'max_attempts': 2}
    async with _live(database_url, redis_url) as live:
        h = live.h
        run = (await h.client.post('/v1/runs', headers=_ALICE, json=spec)).json()
        lease = f'huginn:turn:run-{run["id"]}:lease'
        redis = RedisManager({None: redis_url})
        try:
            async with redis.connect() as client:
                # NOTE: open from creation, so its creator can follow it before any claim
                assert await client.pttl(lease) > 0
                await h.claim(executor)
                # NOTE: past the runner's lease, so the sweep queues the run for another attempt
                live.clock.instant += timedelta(seconds=100)
                await client.delete(lease)
                await h.service.sweep()
                # NOTE: the sweep keeps an unended run's stream alive, whatever the wait
                assert await client.pttl(lease) > 170_000
                # NOTE: and should it lapse anyway, the next attempt carries on after it
                await client.delete(lease)
        finally:
            await redis.dispose()
        await h.claim(executor)
        live.clock.instant += timedelta(days=1)
        await h.service.sweep()

        # NOTE: the run's ending is final; a late event or a sweep cannot reopen its stream
        anyone = RunScope(creator='cli', executors=None)
        detail = await h.service.get(anyone, UUID(run['id']))
        owner = detail.run.origin_channel
        assert isinstance(h.service, RunService)
        stream = h.service.stream()
        assert owner is not None
        assert stream is not None
        late = RunFrame(event='progress', data={'message': 'late'})
        assert await stream.append(run['id'], owner, [late]) == 1
        await stream.keep(run['id'], owner)

        path = f'/v1/runs/{run["id"]}/events'
        events = _frames(
            (
                await h.client.get(
                    path,
                    headers={**_ALICE, 'Accept': 'text/event-stream'},
                )
            ).text,
        )
        assert [(id, name) for id, name, _ in events] == [
            (1, 'attempt'),
            (2, 'retry'),
            (3, 'attempt'),
            (4, 'error'),
        ]
        # Failed runs retain their terminal state when cancellation is requested.
        refused = await h.client.put(f'{path[:-7]}/cancellation', headers=_ALICE)
        assert refused.status_code == 409


@pytest.mark.usefixtures('_migrated')
async def test_a_run_cancelled_before_any_runner_took_it_ends_its_stream(
    database_url: str,
    redis_url: str,
) -> None:
    spec = {'kind': 'digest', 'executors': [_EXECUTORS[42]], 'payload': {}}
    async with _live(database_url, redis_url) as live:
        h = live.h
        run = (await h.client.post('/v1/runs', headers=_ALICE, json=spec)).json()
        cancelled = await h.client.put(
            f'/v1/runs/{run["id"]}/cancellation',
            headers=_ALICE,
        )
        assert cancelled.status_code == 200

        path = f'/v1/runs/{run["id"]}/events'
        events = _frames(
            (
                await h.client.get(
                    path,
                    headers={**_ALICE, 'Accept': 'text/event-stream'},
                )
            ).text,
        )
        assert [name for _, name, _ in events] == ['cancelled']


@pytest.mark.usefixtures('_migrated')
async def test_a_slow_channel_does_not_hold_up_a_runners_claim(
    database_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(services, 'ANNOUNCE', 0.1)
    executor = _EXECUTORS[43]
    async with _harness(database_url) as h:

        async def stuck(*_: object, **__: object) -> None:
            await asyncio.Event().wait()

        monkeypatch.setattr(h.notes, 'notify', stuck)
        scope = TurnScope(actor='u', agent='scout', channel='doraemon', chat='95')
        tool = build_runs(
            h.service,
            RunsToolConfig(kind='runs', executors=(executor,)),
            scope,
        )
        await tool.run(RunsParams(action='create', kind='dev', prompt='go'))

        claimed = await asyncio.wait_for(h.claim(executor), 5)
        assert claimed.status_code == 201


@pytest.mark.usefixtures('_migrated')
async def test_a_chat_workspace_runs_one_attempt_at_a_time(database_url: str) -> None:
    executor = _EXECUTORS[44]
    async with _harness(database_url) as h:
        first = await h.create(executor, origin=('doraemon', 'w1'))
        second = await h.create(executor, origin=('doraemon', 'w1'))
        elsewhere = await h.create(executor, origin=('doraemon', 'w2'))
        apart = [
            await h.create(executor, origin=('doraemon', 'w1'), session_mode='isolated')
            for _ in range(2)
        ]

        claimed = [(await h.claim(executor)).json() for _ in range(4)]
        assert [item['run']['id'] for item in claimed] == [
            str(first.id),
            str(elsewhere.id),
            str(apart[0].id),
            str(apart[1].id),
        ]
        # NOTE: the chat's second run waits for the workspace its first run still holds
        assert (await h.claim(executor)).status_code == 204

        await h.report(
            claimed[0]['attempt']['id'],
            claimed[0]['token'],
            status='succeeded',
        )
        after = (await h.claim(executor)).json()
        assert after['run']['id'] == str(second.id)


@pytest.mark.usefixtures('_migrated')
async def test_a_delegated_turn_resumes_the_session_its_previous_turn_left(
    database_url: str,
) -> None:
    executor = _EXECUTORS[45]
    origin = RunOrigin(agent='scout', actor='u', channel='doraemon', chat='w3')
    async with _harness(database_url) as h:

        def turn(resume: bool) -> asyncio.Task[DelegatedTurn]:
            return asyncio.create_task(
                h.turns.run(
                    origin,
                    (executor,),
                    'go on',
                    instructions=None,
                    resume=resume,
                    timeout_s=60,
                    claim_timeout_s=45,
                ),
            )

        earlier = turn(resume=False)
        first = (await h.claim(executor, wait=30)).json()
        assert first['run']['payload']['session'] is None
        # NOTE: queued while the first still works, so only the claim can know its session
        later = turn(resume=True)
        await asyncio.sleep(0.2)
        assert (await h.claim(executor)).status_code == 204
        await h.report(
            first['attempt']['id'],
            first['token'],
            status='succeeded',
            output={'text': 'one', 'session': 's1'},
        )
        await asyncio.wait_for(earlier, 10)

        second = (await h.claim(executor, wait=30)).json()
        assert second['run']['payload']['session'] == 's1'
        assert second['run']['payload']['sessions'] == {executor: 's1'}
        await h.report(
            second['attempt']['id'],
            second['token'],
            status='succeeded',
            output={'text': 'two', 'session': 's2'},
        )
        assert (await asyncio.wait_for(later, 10)).text == 'two'


@pytest.mark.usefixtures('_migrated')
async def test_a_handed_on_turn_leaves_its_session_to_the_executor_that_finished_it(
    database_url: str,
    redis_url: str,
) -> None:
    first, second = _EXECUTORS[58], _EXECUTORS[59]
    origin = RunOrigin(agent='scout', actor='u', channel='doraemon', chat='w4')
    async with _live(database_url, redis_url) as live:
        h = live.h

        def turn(resume: bool) -> asyncio.Task[DelegatedTurn]:
            return asyncio.create_task(
                h.turns.run(
                    origin,
                    (first, second),
                    'hello',
                    instructions=None,
                    resume=resume,
                    timeout_s=60,
                    claim_timeout_s=45,
                ),
            )

        pending = turn(resume=False)
        claimed = (await h.claim(first, wait=30)).json()
        await live.fail(claimed, reason='rate_limited', retry_after=1)
        handed = (await h.claim(second, wait=30)).json()
        await h.report(
            handed['attempt']['id'],
            handed['token'],
            status='succeeded',
            output={'text': 'hi', 'session': 's-second'},
        )
        await asyncio.wait_for(pending, 10)

        # NOTE: the first executor is back; it never reported a session in this chat
        live.clock.instant += timedelta(seconds=5)
        later = turn(resume=True)
        again = (await h.claim(first, wait=30)).json()
        await h.report(
            again['attempt']['id'],
            again['token'],
            status='succeeded',
            output={'text': 'ok'},
        )
        await asyncio.wait_for(later, 10)
        assert again['run']['payload']['sessions'] == {first: None, second: 's-second'}
        assert again['run']['payload']['session'] is None


@pytest.mark.usefixtures('_migrated')
async def test_a_background_run_leaves_its_chat_free_for_the_next_turn(
    database_url: str,
    redis_url: str,
) -> None:
    executor = _EXECUTORS[57]
    async with _live(database_url, redis_url) as live:
        h = live.h
        scope = TurnScope(actor='u', agent='scout', channel='doraemon', chat='w5')
        tool = build_runs(
            h.service,
            RunsToolConfig(kind='runs', executors=(executor,)),
            scope,
        )
        await tool.run(RunsParams(action='create', kind='dev', prompt='long work'))
        live.clock.instant += timedelta(seconds=1)
        background = (await h.claim(executor)).json()
        assert background['run']['workspace_key'] == f'run:{background["run"]["id"]}'

        # NOTE: the person writes again while the background run still works
        origin = RunOrigin(agent='scout', actor='u', channel='doraemon', chat='w5')
        turn = asyncio.create_task(
            h.turns.run(
                origin,
                (executor,),
                'are you there?',
                instructions=None,
                resume=True,
                timeout_s=60,
                claim_timeout_s=45,
            ),
        )
        claimed = (await h.claim(executor, wait=30)).json()
        await h.report(
            claimed['attempt']['id'],
            claimed['token'],
            status='succeeded',
            output={'text': 'here'},
        )
        assert (await asyncio.wait_for(turn, 10)).text == 'here'


async def _rest(h: Harness, executor: str) -> httpx2.Response:
    await h.create(executor)
    return await h.claim(executor)


def _frames(body: str) -> list[tuple[int, str, dict[str, Any]]]:
    frames = []
    for block in body.split('\n\n'):
        fields = dict(
            line.split(': ', 1) for line in block.splitlines() if ': ' in line
        )
        if 'event' in fields:
            frames.append(
                (
                    int(fields['id'].rsplit(':', 1)[-1]),
                    fields['event'],
                    json.loads(fields['data']),
                ),
            )
    return frames


@pytest.mark.usefixtures('_migrated')
async def test_a_run_streams_its_events_to_the_chat_that_queued_it(
    database_url: str,
    redis_url: str,
) -> None:
    executor = _EXECUTORS[32]
    async with _live(database_url, redis_url) as live:
        h = live.h
        spec = {'kind': 'dev', 'executors': [executor], 'conversation': 'c3'}
        run = (await h.client.post('/v1/runs', headers=_ALICE, json=spec)).json()
        claimed = (await h.claim(executor)).json()
        attempt, token = claimed['attempt']['id'], claimed['token']
        path = f'/v1/attempts/{attempt}/events'
        bearer = {'Authorization': f'Bearer {token}'}

        def event(seq: int, name: str, **data: object) -> dict[str, object]:
            return {'seq': seq, 'event': name, 'data': data}

        sent = await h.client.post(
            path,
            headers=bearer,
            json={
                'events': [
                    event(1, 'progress', text='cloning'),
                    event(2, 'delta', text='half', executor='forged'),
                ],
            },
        )
        # NOTE: the answer was lost, so the runner sends both again with a third
        again = await h.client.post(
            path,
            headers=bearer,
            json={
                'events': [
                    event(1, 'progress', text='cloning'),
                    event(2, 'delta', text='half'),
                    event(3, 'delta', text=' done'),
                ],
            },
        )
        forged = await h.client.post(
            path,
            headers={'Authorization': 'Bearer nope'},
            json={'events': [event(4, 'delta', text='x')]},
        )
        unknown = await h.client.post(
            path,
            headers=bearer,
            json={'events': [event(4, 'shell', command='rm')]},
        )
        assert (sent.json(), again.json()) == ({'accepted': 2}, {'accepted': 3})
        assert (forged.status_code, unknown.status_code) == (404, 422)

        stream = f'/v1/runs/{run["id"]}/events'
        bob = {**_WEB, 'X-Huginn-User': 'bob'}
        assert (await h.client.get(stream, headers=bob)).status_code == 404

        await h.report(attempt, token, status='succeeded', output={'text': 'ok'})
        late = await h.client.post(
            path,
            headers=bearer,
            json={'events': [event(5, 'delta', text='late')]},
        )
        assert late.status_code == 409

        whole_response = await h.client.get(
            stream,
            headers={**_ALICE, 'Accept': 'text/event-stream'},
        )
        whole = _frames(whole_response.text)
        assert [(name, data.get('text')) for _, name, data in whole] == [
            ('attempt', None),
            ('progress', 'cloning'),
            ('delta', 'half'),
            ('delta', ' done'),
            ('done', None),
        ]
        assert whole[0][2] == {
            'number': 1,
            'executor': executor,
            'model': None,
            'runner': 'workstation',
        }
        assert {data['executor'] for _, name, data in whole[1:4]} == {executor}

        epoch = next(
            line[4:].split(':')[0]
            for line in whole_response.text.splitlines()
            if line.startswith('id: ')
        )
        rest = await h.client.get(
            stream,
            headers={
                **_ALICE,
                'Accept': 'text/event-stream',
                'Last-Event-ID': f'{epoch}:3',
            },
        )
        assert [frame[:2] for frame in _frames(rest.text)] == [
            (4, 'delta'),
            (5, 'done'),
        ]


@pytest.mark.usefixtures('_migrated')
async def test_events_the_stream_could_not_keep_are_left_for_a_resend(
    database_url: str,
    redis_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executor = _EXECUTORS[38]
    async with _live(database_url, redis_url) as live:
        h = live.h
        spec = {'kind': 'dev', 'executors': [executor], 'conversation': 'c5'}
        run = (await h.client.post('/v1/runs', headers=_ALICE, json=spec)).json()
        claimed = (await h.claim(executor)).json()
        path = f'/v1/attempts/{claimed["attempt"]["id"]}/events'
        bearer = {'Authorization': f'Bearer {claimed["token"]}'}
        batch = {
            'events': [
                {'seq': 1, 'event': 'progress', 'data': {'text': 'cloning'}},
                {'seq': 2, 'event': 'delta', 'data': {'text': 'half'}},
            ],
        }

        append = RunStream.append

        async def broken(*_: object, **__: object) -> None:
            raise ConnectionError

        monkeypatch.setattr(RunStream, 'append', broken)
        lost = await h.client.post(path, headers=bearer, json=batch)
        monkeypatch.setattr(RunStream, 'append', append)
        again = await h.client.post(path, headers=bearer, json=batch)

        assert (lost.json(), again.json()) == ({'accepted': 0}, {'accepted': 2})
        await h.report(claimed['attempt']['id'], claimed['token'], status='succeeded')
        whole = _frames(
            (
                await h.client.get(
                    f'/v1/runs/{run["id"]}/events',
                    headers={**_ALICE, 'Accept': 'text/event-stream'},
                )
            ).text,
        )
        assert [name for _, name, _ in whole] == [
            'attempt',
            'progress',
            'delta',
            'done',
        ]


@pytest.mark.usefixtures('_migrated')
async def test_events_a_lapsed_stream_dropped_are_left_for_a_resend(
    database_url: str,
    redis_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executor = _EXECUTORS[34]
    async with _live(database_url, redis_url) as live:
        h = live.h
        spec = {'kind': 'dev', 'executors': [executor], 'conversation': 'c6'}
        run = (await h.client.post('/v1/runs', headers=_ALICE, json=spec)).json()
        claimed = (await h.claim(executor)).json()
        path = f'/v1/attempts/{claimed["attempt"]["id"]}/events'
        bearer = {'Authorization': f'Bearer {claimed["token"]}'}
        batch = {
            'events': [
                {'seq': 1, 'event': 'progress', 'data': {'text': 'cloning'}},
                {'seq': 2, 'event': 'delta', 'data': {'text': 'half'}},
            ],
        }

        async def lapsed(*_: object, **__: object) -> int:
            return -1

        async def full(*_: object, **__: object) -> bool:
            return False

        # NOTE: the stream lapsed and no room is left to open it again
        with monkeypatch.context() as patch:
            patch.setattr(RedisReplayStore, 'append', lapsed)
            patch.setattr(RedisReplayStore, 'open', full)
            lost = await h.client.post(path, headers=bearer, json=batch)
        again = await h.client.post(path, headers=bearer, json=batch)

        assert (lost.json(), again.json()) == ({'accepted': 0}, {'accepted': 2})
        await h.report(claimed['attempt']['id'], claimed['token'], status='succeeded')
        whole = _frames(
            (
                await h.client.get(
                    f'/v1/runs/{run["id"]}/events',
                    headers={**_ALICE, 'Accept': 'text/event-stream'},
                )
            ).text,
        )
        assert [name for _, name, _ in whole] == [
            'attempt',
            'progress',
            'delta',
            'done',
        ]


@pytest.mark.usefixtures('_migrated')
async def test_a_batch_cut_short_is_accepted_up_to_what_was_kept(
    database_url: str,
    redis_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executor = _EXECUTORS[35]
    async with _live(database_url, redis_url) as live:
        h = live.h
        spec = {'kind': 'dev', 'executors': [executor], 'conversation': 'c7'}
        run = (await h.client.post('/v1/runs', headers=_ALICE, json=spec)).json()
        claimed = (await h.claim(executor)).json()
        path = f'/v1/attempts/{claimed["attempt"]["id"]}/events'
        bearer = {'Authorization': f'Bearer {claimed["token"]}'}
        batch = {
            'events': [
                {'seq': 1, 'event': 'progress', 'data': {'text': 'cloning'}},
                {'seq': 2, 'event': 'delta', 'data': {'text': 'half'}},
            ],
        }

        append = RedisReplayStore.append
        calls = 0

        async def flaky(
            self: RedisReplayStore,
            identifier: str,
            token: str,
            frame: str,
            ending: str,
            checkpoint: RunCheckpoint | None = None,
        ) -> int:
            nonlocal calls
            calls += 1
            if calls == 2:
                raise ConnectionError
            return await append(self, identifier, token, frame, ending, checkpoint)

        with monkeypatch.context() as patch:
            patch.setattr(RedisReplayStore, 'append', flaky)
            cut = await h.client.post(path, headers=bearer, json=batch)
        again = await h.client.post(path, headers=bearer, json=batch)

        assert (cut.json(), again.json()) == ({'accepted': 1}, {'accepted': 2})
        await h.report(claimed['attempt']['id'], claimed['token'], status='succeeded')
        whole = _frames(
            (
                await h.client.get(
                    f'/v1/runs/{run["id"]}/events',
                    headers={**_ALICE, 'Accept': 'text/event-stream'},
                )
            ).text,
        )
        assert [name for _, name, _ in whole] == [
            'attempt',
            'progress',
            'delta',
            'done',
        ]


@pytest.mark.usefixtures('_migrated')
async def test_a_run_reads_its_inputs_and_hands_back_artifacts(
    database_url: str,
    redis_url: str,
) -> None:
    executor = _EXECUTORS[33]
    async with _live(database_url, redis_url) as live:
        h = live.h

        def owner(user: str) -> str:
            return f'{user_channel_prefix("web")}{sha256(user.encode()).hexdigest()}'

        async def upload(user: str, text: str) -> str:
            blob = await h.blobs.save('text/plain', text.encode(), kind='document')
            await h.blobs.grant(blob.id, owner(user), filename='notes.txt')
            return str(blob.id)

        mine, theirs = await upload('alice', 'spec v2'), await upload('bob', 'secret')
        spec = {'kind': 'dev', 'executors': [executor], 'conversation': 'c4'}
        stolen = await h.client.post(
            '/v1/runs',
            headers=_ALICE,
            json={**spec, 'inputs': [theirs]},
        )
        assert stolen.status_code == 404
        run = (
            await h.client.post(
                '/v1/runs',
                headers=_ALICE,
                json={**spec, 'inputs': [mine]},
            )
        ).json()

        claimed = (await h.claim(executor)).json()
        assert claimed['run']['id'] == run['id']
        assert [(item['blob'], item['name']) for item in claimed['run']['inputs']] == [
            (mine, 'notes.txt'),
        ]
        attempt, bearer = (
            claimed['attempt']['id'],
            {
                'Authorization': f'Bearer {claimed["token"]}',
            },
        )
        read = await h.client.get(
            f'/v1/attempts/{attempt}/blobs/{mine}',
            headers=bearer,
        )
        assert (read.content, read.headers['x-filename']) == (b'spec v2', 'notes.txt')
        other = await h.client.get(
            f'/v1/attempts/{attempt}/blobs/{theirs}',
            headers=bearer,
        )
        assert other.status_code == 404

        made = await h.client.post(
            f'/v1/attempts/{attempt}/blobs',
            headers={
                **bearer,
                'Content-Type': 'text/markdown',
                'X-Filename': 'r%C3%A9sum%C3%A9.md',
            },
            content=b'# report',
        )
        assert made.status_code == 201
        artifact = made.json()
        assert (artifact['kind'], artifact['name']) == ('document', 'résumé.md')
        made_id = UUID(artifact['blob'])
        assert artifact['url'] == f'/v1/blobs/{made_id}'
        assert h.blobs.blobs[made_id].data == b'# report'
        assert await h.blobs.granted(made_id, owner('alice')) is not None
        assert await h.blobs.granted(made_id, owner('bob')) is None

        await h.report(attempt, claimed['token'], status='succeeded')
        gone = await h.client.get(
            f'/v1/attempts/{attempt}/blobs/{mine}',
            headers=bearer,
        )
        assert gone.status_code == 409
        events = _frames(
            (
                await h.client.get(
                    f'/v1/runs/{run["id"]}/events',
                    headers={**_ALICE, 'Accept': 'text/event-stream'},
                )
            ).text,
        )
        assert [name for _, name, _ in events] == ['attempt', 'attachment', 'done']
        assert events[1][2]['blob'] == artifact['blob']


@pytest.mark.usefixtures('_migrated')
async def test_a_background_run_hands_the_chat_the_files_it_made(
    database_url: str,
) -> None:
    executor = _EXECUTORS[8]
    async with _harness(database_url) as h:
        await h.create(executor, origin=('doraemon', '92'), notify='finish')
        claimed = (await h.claim(executor)).json()
        made = await h.client.post(
            f'/v1/attempts/{claimed["attempt"]["id"]}/blobs',
            headers={
                'Authorization': f'Bearer {claimed["token"]}',
                'Content-Type': 'text/markdown',
                'X-Filename': 'digest.md',
            },
            content=b'# digest',
        )
        assert made.status_code == 201
        from sqlalchemy.dialects.postgresql import insert

        from app.features.blobs.sources.sqlalchemy import BlobRecord
        from app.features.conversations.delivery import Delivery
        from app.features.conversations.sources.sqlalchemy import (
            EventBlobRecord,
            EventMessageRecord,
            EventRecord,
        )

        blob = h.blobs.blobs[UUID(made.json()['blob'])]
        async with h.database.transaction() as session:
            await session.execute(
                insert(BlobRecord)
                .values(
                    id=blob.id,
                    sha256=blob.sha256,
                    mime=blob.mime,
                    size_bytes=blob.size,
                    kind=blob.kind,
                    data=blob.data,
                )
                .on_conflict_do_nothing(),
            )
            stored = await session.scalar(
                select(BlobRecord).where(BlobRecord.sha256 == blob.sha256),
            )
            assert stored is not None
            if stored.id != blob.id:
                copied = blob.model_copy(update={'id': stored.id})
                h.blobs.blobs[copied.id] = copied
                for (identifier, owner), name in tuple(h.blobs.grants.items()):
                    if identifier == blob.id:
                        h.blobs.grants[copied.id, owner] = name
                        del h.blobs.grants[identifier, owner]
                blob = copied
        h.database.session_info['outbox_delivery'] = lambda channel: (
            channel == 'doraemon'
        )
        # Existing sessions copy info, so set the factory before recording the output.
        for factory in h.database.session_makers.values():
            factory.configure(info=h.database.session_info)
        await h.report(claimed['attempt']['id'], claimed['token'], status='succeeded')
        async with h.database.session() as session:
            event = await session.scalar(
                select(EventRecord).where(
                    EventRecord.agent_run_id == UUID(claimed['run']['id']),
                    EventRecord.body['media_kind'].as_string() == 'document',
                ),
            )
            assert event is not None
            assert isinstance(event.body, dict)
            assert event.body['name'] == 'digest.md'
            assert (
                await session.scalar(
                    select(EventBlobRecord.blob_id).where(
                        EventBlobRecord.event_id == event.id,
                    ),
                )
                == blob.id
            )
            row = await session.scalar(
                select(EventMessageRecord).where(
                    EventMessageRecord.event_id == event.id,
                ),
            )
            assert row is not None
            plan = Delivery.model_validate(row).plan
            assert plan.operation == 'artifact'
            assert plan.payload['blob'] == str(blob.id)
            assert row.external_chat_id == '92'
        assert not h.notes.files


@pytest.mark.usefixtures('_migrated')
async def test_a_delegated_turn_hands_the_chats_files_to_the_runner(
    database_url: str,
    redis_url: str,
) -> None:
    executor = _EXECUTORS[39]
    origin = RunOrigin(agent='scout', actor='u', channel='doraemon', chat='89')
    async with _live(database_url, redis_url) as live:
        h = live.h
        turn = asyncio.create_task(
            h.turns.run(
                origin,
                (executor,),
                'read the spec',
                instructions=None,
                resume=False,
                timeout_s=60,
                claim_timeout_s=45,
                files=(RunFile(mime='text/plain', data=b'spec v3', name='spec.txt'),),
            ),
        )
        claimed = (await h.claim(executor, wait=30)).json()
        [given] = claimed['run']['inputs']
        assert (given['name'], given['mime'], given['size']) == (
            'spec.txt',
            'text/plain',
            7,
        )
        read = await h.client.get(
            f'/v1/attempts/{claimed["attempt"]["id"]}/blobs/{given["blob"]}',
            headers={'Authorization': f'Bearer {claimed["token"]}'},
        )
        assert read.content == b'spec v3'
        assert await h.blobs.granted(UUID(given['blob']), 'doraemon') is not None

        await h.report(
            claimed['attempt']['id'],
            claimed['token'],
            status='succeeded',
            output={'text': 'read'},
        )
        assert (await asyncio.wait_for(turn, 10)).text == 'read'


@pytest.mark.usefixtures('_migrated')
async def test_a_guided_delegated_turn_forwards_steers_and_dies_with_its_caller(
    database_url: str,
    redis_url: str,
) -> None:
    executor = _EXECUTORS[11]
    origin = RunOrigin(agent='scout', actor='u', channel='doraemon', chat='93')
    person = uuid4()
    queued = list[UUID]()

    async def heard(run: UUID) -> None:
        queued.append(run)

    async with _live(database_url, redis_url) as live:
        h = live.h
        async with h.database.transaction() as session:
            session.add(
                UserRecord(
                    id=person,
                    handle=f'steer-{person.hex[:8]}',
                    display_name='Han',
                    created_at=live.clock.now(),
                    updated_at=live.clock.now(),
                ),
            )
        local = LocalRuns(h.database, GUIDManager(), live.clock)
        claim = await local.start(origin, 'hello', source='chat', timeout_s=60)
        await h.service.steer(ADMIN, claim.run, 'keep the API', person)
        turn = asyncio.create_task(
            h.turns.run(
                origin,
                (executor,),
                'refactor it',
                instructions=None,
                resume=False,
                timeout_s=60,
                claim_timeout_s=45,
                guidance=partial(local.take_steers, claim),
                on_run=heard,
            ),
        )
        claimed = (await h.claim(executor, wait=30)).json()
        run = UUID(claimed['run']['id'])
        assert queued == [run]
        lease = (await h.renew(claimed['attempt']['id'], claimed['token'])).json()
        for _ in range(100):
            if lease['steers']:
                break
            await asyncio.sleep(0.1)
            lease = (await h.renew(claimed['attempt']['id'], claimed['token'])).json()
        assert [item['text'] for item in lease['steers']] == ['keep the API']
        # NOTE: the steer the runner gets still names the person who gave it
        async with h.database.session() as session:
            given = await session.scalar(
                select(AgentRunSteerRecord.account_id).where(
                    AgentRunSteerRecord.agent_run_id == run,
                ),
            )
        assert given == person

        # NOTE: whoever waits on the turn gives up, such as a trigger worker cancelling it
        turn.cancel()
        with pytest.raises(asyncio.CancelledError):
            await turn
        assert (await h.state(run))[0] == 'cancelled'
        assert (await h.renew(claimed['attempt']['id'], claimed['token'])).json()[
            'cancelled'
        ]


@pytest.mark.usefixtures('_migrated')
async def test_a_chat_steers_and_cancels_its_delegated_turn(
    database_url: str,
    redis_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executor = _EXECUTORS[37]
    origin = RunOrigin(agent='scout', actor='u', channel='doraemon', chat='88')
    async with _live(database_url, redis_url) as live:
        h = live.h
        turn = asyncio.create_task(
            h.turns.run(
                origin,
                (executor,),
                'refactor it',
                instructions=None,
                resume=False,
                timeout_s=60,
                claim_timeout_s=45,
            ),
        )
        assert isinstance(h.service, RunService)
        h.service.announce_after = 0
        claimed = (await h.claim(executor, wait=30)).json()
        run = UUID(claimed['run']['id'])
        await asyncio.gather(*h.service._tasks)

        # NOTE: the progress message is what a person replies to in order to steer
        channel, chat, text = h.notes.sent[-1]
        progress = f'[System] Still working on {executor}. Reply to steer.'
        assert (channel, chat, text) == ('doraemon', '88', progress)
        anchor = await h.anchors.lookup('doraemon', '88', f'msg:{len(h.notes.sent)}')
        assert anchor is not None
        assert (anchor.kind, anchor.context) == (ANCHOR, {'run': str(run)})
        options = h.notes.options[-1]
        assert options is not None
        [button] = options.actions
        assert (button.label, button.value) == (CANCEL, f'/cancel {run}')

        assert not await h.chats.steer('doraemon', 'other', run, 'not yours')
        assert await h.chats.steer('doraemon', '88', run, 'keep the API')
        lease = await h.renew(claimed['attempt']['id'], claimed['token'])
        assert [item['text'] for item in lease.json()['steers']] == ['keep the API']

        await h.chats.cancel('doraemon', 'other', run)
        assert (await h.state(run))[0] == 'running'
        # NOTE: the button names its run, so another run of the chat keeps going
        bystander = await h.create(executor, origin=('doraemon', '88'))
        await h.chats.cancel('doraemon', '88', run)
        await h.chats.cancel('doraemon', '88', run)
        assert (await h.state(run))[0] == 'cancelled'
        assert (await h.state(bystander.id))[0] == 'queued'
        await h.chats.cancel('doraemon', '88', bystander.id)
        assert (await h.renew(claimed['attempt']['id'], claimed['token'])).json()[
            'cancelled'
        ]
        await h.report(
            claimed['attempt']['id'],
            claimed['token'],
            status='failed',
            error='cancelled in Huginn',
        )
        stopped = await asyncio.wait_for(turn, 10)
        assert stopped == DelegatedTurn(text='', ending='cancelled', executor=executor)
        assert not await h.chats.steer('doraemon', '88', run, 'too late')

        # NOTE: cancelled before any runner took it, the turn still stops, not falls back
        create = h.service.create
        created = asyncio.get_running_loop().create_future()

        async def noted(scope: RunScope, spec: RunSpec) -> tuple[Run, bool]:
            made = await create(scope, spec)
            created.set_result(made[0].id)
            return made

        monkeypatch.setattr(h.service, 'create', noted)
        waiting = asyncio.create_task(
            h.turns.run(
                origin,
                (executor,),
                'again',
                instructions=None,
                resume=False,
                timeout_s=60,
                claim_timeout_s=45,
            ),
        )
        queued = await asyncio.wait_for(created, 5)
        await h.chats.cancel('doraemon', '88', queued)
        assert await asyncio.wait_for(waiting, 10) == DelegatedTurn(
            text='',
            ending='cancelled',
        )


@pytest.mark.usefixtures('_migrated')
async def test_a_chat_follows_steers_and_cancels_a_run_its_agent_queued(
    database_url: str,
    redis_url: str,
) -> None:
    executor = _EXECUTORS[15]
    async with _live(database_url, redis_url) as live:
        h = live.h
        scope = TurnScope(actor='u', agent='scout', channel='doraemon', chat='b1')
        tool = build_runs(
            h.service,
            RunsToolConfig(kind='runs', executors=(executor,)),
            scope,
        )
        queued = await tool.run(RunsParams(action='create', kind='dev', prompt='go'))
        run = UUID(queued.split()[2])
        # NOTE: nothing runs yet, so there is nothing to steer or stop by reply
        assert h.notes.sent == []

        claimed = (await h.claim(executor)).json()
        assert h.notes.sent == []

        # NOTE: asked how it goes, the agent reads the run's latest events
        await h.client.post(
            f'/v1/attempts/{claimed["attempt"]["id"]}/events',
            headers={'Authorization': f'Bearer {claimed["token"]}'},
            json={
                'events': [
                    {'seq': 1, 'event': 'progress', 'data': {'text': 'cloning'}},
                ],
            },
        )
        detail = await tool.run(RunsParams(action='get', id=str(run)))
        assert detail.splitlines()[-1] == '  progress {"text": "cloning"}'

        assert await h.chats.steer('doraemon', 'b1', run, 'also lint')
        lease = (await h.renew(claimed['attempt']['id'], claimed['token'])).json()
        assert [item['text'] for item in lease['steers']] == ['also lint']

        await live.fail(claimed, error='flaky', retry_after=0)
        again = (await h.claim(executor)).json()
        assert h.notes.sent == []

        await h.chats.cancel('doraemon', 'b1', run)
        assert (await h.renew(again['attempt']['id'], again['token'])).json()[
            'cancelled'
        ]


@pytest.mark.usefixtures('_migrated')
async def test_a_chat_turn_is_a_run_the_chat_lists_steers_and_cancels(
    database_url: str,
    redis_url: str,
) -> None:
    async with _live(database_url, redis_url) as live:
        h = live.h
        local = LocalRuns(h.database, GUIDManager(), live.clock)
        origin = RunOrigin(agent='scout', actor='u', channel='doraemon', chat='l1')
        claim = await local.start(origin, 'hello', source='chat', timeout_s=60)
        run = claim.run

        scope = RunScope(
            creator='chat:doraemon',
            executors=frozenset(),
            channel='doraemon',
            chat='l1',
        )
        [listed] = (await h.service.list(scope, statuses=('running',))).runs
        assert (listed.id, listed.runtime, listed.kind) == (run, 'api', 'turn')

        assert await h.chats.steer('doraemon', 'l1', run, 'also lint')
        assert await local.take_steers(claim) == [RunSteer(text='also lint')]
        assert await local.take_steers(claim) == []

        await h.chats.cancel('doraemon', 'l1', run)
        assert await local.cancelled(run)
        # NOTE: a turn that ends on its own after the cancel still ends cancelled
        await local.finish(claim, 'succeeded')
        assert await h.state(run) == ('cancelled', None, True)


@pytest.mark.usefixtures('_migrated')
async def test_the_runs_tool_leaves_the_chats_own_turns_alone(
    database_url: str,
    redis_url: str,
) -> None:
    executor = _EXECUTORS[7]
    async with _live(database_url, redis_url) as live:
        h = live.h
        local = LocalRuns(h.database, GUIDManager(), live.clock)
        origin = RunOrigin(agent='scout', actor='u', channel='doraemon', chat='t1')
        scope = TurnScope(actor='u', agent='scout', channel='doraemon', chat='t1')
        tool = build_runs(
            h.service,
            RunsToolConfig(kind='runs', executors=(executor,)),
            scope,
        )
        queued = await tool.run(RunsParams(action='create', kind='dev', prompt='go'))
        # NOTE: more turns than a page holds, so the tool must page past them
        turns = [
            (await local.start(origin, f'turn {n}', source='chat', timeout_s=60)).run
            for n in range(25)
        ]

        listed = await tool.run(RunsParams(action='list'))
        assert queued.split()[2] in listed
        assert all(str(turn) not in listed for turn in turns)
        for action in ('get', 'cancel', 'steer'):
            refused = await tool.run(
                RunsParams(action=action, id=str(turns[0]), prompt='stop'),
            )
            assert refused.startswith('The runs tool could not do that')
        assert await h.state(turns[0]) == ('running', None, False)
        # NOTE: nor can it pass work off as a turn, which would hide it from itself
        for kind in ('turn', 'Big Job'):
            made = await tool.run(RunsParams(action='create', kind=kind, prompt='go'))
            assert made.startswith('The runs tool could not do that')


@pytest.mark.usefixtures('_migrated')
async def test_the_sweep_ends_a_chat_turn_its_process_left_open(
    database_url: str,
    redis_url: str,
) -> None:
    async with _live(database_url, redis_url) as live:
        h = live.h
        local = LocalRuns(h.database, GUIDManager(), live.clock)
        origin = RunOrigin(agent='scout', actor='u', channel='doraemon', chat='l2')
        lost = await local.start(origin, 'hello', source='chat', timeout_s=600)
        stopped = await local.start(origin, 'again', source='chat', timeout_s=600)
        alive = await local.start(origin, 'and now', source='chat', timeout_s=1)
        await h.chats.cancel('doraemon', 'l2', stopped.run)
        assert not await local.hold(stopped)

        live.clock.instant += timedelta(seconds=20)
        assert await local.hold(alive)
        await h.service.sweep()
        assert await h.state(lost.run) == ('running', None, False)

        live.clock.instant += timedelta(seconds=20)
        await h.service.sweep()
        assert await h.state(lost.run) == (
            'failed',
            'Huginn stopped before the turn ended',
            True,
        )
        assert await h.state(stopped.run) == ('cancelled', None, True)
        # NOTE: a turn that renews its lease goes on, whatever its timeout
        assert await h.state(alive.run) == ('running', None, False)
        assert not await local.hold(lost)
        await local.finish(alive, 'succeeded')

        # NOTE: a week on, the finished turns are pruned; a runner's run would stay
        kept = await h.create(_EXECUTORS[2], origin=('doraemon', 'l2'))
        await h.chats.cancel('doraemon', 'l2', kept.id)
        live.clock.instant += timedelta(days=8)
        await h.service.sweep()
        for gone in (lost, stopped):
            with pytest.raises(RunNotFoundError):
                await h.state(gone.run)
        assert (await h.state(kept.id))[0] == 'cancelled'


@pytest.mark.usefixtures('_migrated')
async def test_a_cancelled_run_frees_its_workspace_while_its_runner_still_renews(
    database_url: str,
    redis_url: str,
) -> None:
    executor = _EXECUTORS[74]
    async with _live(database_url, redis_url) as live:
        h, chat = live.h, uuid4().hex
        first = await h.create(executor, origin=('doraemon', chat), timeout_s=3600)
        live.sync(first)
        claimed = (await h.claim(executor)).json()
        following = await h.create(executor, origin=('doraemon', chat))
        await h.service.cancel(ADMIN, first.id)
        for _ in range(4):
            live.clock.instant += timedelta(seconds=22)
            lease = await h.renew(claimed['attempt']['id'], claimed['token'])
            assert lease.json()['cancelled'] is True
            await h.service.sweep()
        assert await h.state(first.id) == ('cancelled', None, False)

        live.clock.instant += timedelta(seconds=17)
        await h.service.sweep()
        assert (await h.state(first.id))[2] is True
        assert (await h.claim(executor)).json()['run']['id'] == str(following.id)


_ENDINGS = {
    'succeeded': ('succeeded', 1),
    'failed': ('failed', 1),
    'cancelled_queued': ('cancelled', 0),
    'cancelled_running': ('cancelled', 0),
    'lapsed': ('failed', 1),
    'expired': ('failed', 1),
}


@pytest.mark.parametrize('path', list(_ENDINGS))
@pytest.mark.usefixtures('_migrated')
async def test_every_ending_is_final_and_told_as_its_policy_says(
    database_url: str,
    redis_url: str,
    path: str,
) -> None:
    executor = _EXECUTORS[46 + list(_ENDINGS).index(path)]
    status, told = _ENDINGS[path]
    async with _live(database_url, redis_url) as live:
        h = live.h
        run = await h.create(
            executor,
            origin=('doraemon', f'end-{path}'),
            notify='finish',
            max_attempts=1,
            expires_after=timedelta(seconds=30),
        )
        live.sync(run)
        queued = path in {'cancelled_queued', 'expired'}
        claimed = None if queued else (await h.claim(executor)).json()
        match path:
            case 'succeeded':
                assert claimed is not None
                await h.report(
                    claimed['attempt']['id'],
                    claimed['token'],
                    status='succeeded',
                    output={'text': 'done'},
                )
            case 'failed':
                assert claimed is not None
                await live.fail(claimed)
            case 'cancelled_queued':
                await h.service.cancel(ADMIN, run.id)
            case 'cancelled_running':
                assert claimed is not None
                await h.service.cancel(ADMIN, run.id)
                # NOTE: a 2xx cancel wins over the runner's success that crossed it
                await h.report(
                    claimed['attempt']['id'],
                    claimed['token'],
                    status='succeeded',
                    output={'text': 'done'},
                )
            case 'lapsed':
                live.clock.advance(timedelta(seconds=100))
                await h.service.sweep()
            case _:
                live.clock.advance(timedelta(seconds=31))
                await h.service.sweep()

        ended = (await h.service.get(ADMIN, run.id)).run
        assert ended.status == status
        assert ended.finished_at is not None

        # NOTE: nothing that comes after the ending may move it or tell the chat again
        if claimed is not None:
            await h.report(
                claimed['attempt']['id'],
                claimed['token'],
                status='succeeded',
                output={'text': 'again'},
            )
        with contextlib.suppress(RunConflictError):
            await h.service.cancel(ADMIN, run.id)
        live.clock.advance(timedelta(days=1))
        await h.service.sweep()

        after = (await h.service.get(ADMIN, run.id)).run
        assert (after.status, after.finished_at, after.output) == (
            ended.status,
            ended.finished_at,
            ended.output,
        )
        notices = [
            note[2] for note in h.notes.sent if note[:2] == ('doraemon', f'end-{path}')
        ]
        assert len(notices) == told
        assert all(str(run.id) not in text for text in notices)


@pytest.mark.usefixtures('_migrated')
async def test_a_requeued_run_leaves_every_executor_a_window_before_it_expires(
    database_url: str,
    redis_url: str,
) -> None:
    first, second = _EXECUTORS[52], _EXECUTORS[53]
    async with _live(database_url, redis_url) as live:
        h = live.h
        run = await h.create(
            first,
            executors=(first, second),
            claim_timeout_s=45,
            expires_after=timedelta(seconds=100),
        )
        live.sync(run)
        assert (await h.claim(first)).status_code == 201
        # NOTE: the first lost its lease, so it is not resting and still goes first
        live.clock.advance(timedelta(seconds=100))
        await h.service.sweep()
        live.clock.advance(timedelta(seconds=46))

        handed = await h.claim(second)
        assert handed.status_code == 201
        assert handed.json()['run']['id'] == str(run.id)


@pytest.mark.usefixtures('_migrated')
async def test_a_steer_the_run_ended_before_taking_is_listed_as_unapplied(
    database_url: str,
    redis_url: str,
) -> None:
    executor = _EXECUTORS[54]
    async with _live(database_url, redis_url) as live:
        h = live.h
        run = await h.create(executor)
        live.sync(run)
        claimed = (await h.claim(executor)).json()
        taken = await h.service.steer(ADMIN, run.id, 'taken')
        await h.service.steer(ADMIN, run.id, 'too late')
        assert (await h.service.get(ADMIN, run.id)).unapplied == ()

        await h.service.renew(
            UUID(claimed['attempt']['id']),
            claimed['token'],
            (taken.id,),
        )
        await h.report(claimed['attempt']['id'], claimed['token'], status='succeeded')

        detail = await h.service.get(ADMIN, run.id)
        assert [steer.text for steer in detail.unapplied] == ['too late']


@pytest.mark.usefixtures('_migrated')
async def test_a_delegated_turn_that_times_out_as_its_run_succeeds_keeps_the_answer(
    database_url: str,
    redis_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executor = _EXECUTORS[55]
    origin = RunOrigin(agent='scout', actor='u', channel='doraemon', chat='late-win')
    async with _live(database_url, redis_url) as live:
        h = live.h
        assert isinstance(h.turns, TurnDelegate)
        waited = h.turns._finished

        async def crossed(
            scope: RunScope,
            run: UUID,
            timeout_s: int,
            guidance: Callable[[UUID], Awaitable[object]] | None,
        ) -> RunDetail:
            detail = await waited(scope, run, timeout_s, guidance)
            # NOTE: the runner succeeds after the turn stopped waiting, before it cancels
            claimed = (await h.claim(executor)).json()
            await h.report(
                claimed['attempt']['id'],
                claimed['token'],
                status='succeeded',
                output={'text': 'just in time'},
            )
            return detail

        monkeypatch.setattr(h.turns, '_finished', crossed)
        turn = await h.turns.run(
            origin,
            (executor,),
            'go',
            instructions=None,
            resume=False,
            timeout_s=1,
            claim_timeout_s=45,
        )
        assert (turn.text, turn.ending) == ('just in time', 'complete')


async def test_model_rate_limit_leaves_other_models_claimable(
    database_url: str,
    redis_url: str,
) -> None:
    from app.contracts.runs import ExecutorSelection

    executor = _EXECUTORS[49]
    async with _live(database_url, redis_url) as live:
        h = live.h
        await h.create(
            executor,
            executors=(ExecutorSelection(executor=executor, model='sonnet'),),
        )
        claimed = (await h.claim(executor)).json()
        await live.fail(claimed, reason='rate_limited', scope='model', retry_after=600)
        blocked = await h.create(
            executor,
            executors=(ExecutorSelection(executor=executor, model='sonnet'),),
        )
        alternate = await h.create(
            executor,
            executors=(ExecutorSelection(executor=executor, model='opus'),),
        )
        following = (await h.claim(executor)).json()
        assert following['run']['id'] == str(alternate.id)
        assert following['attempt']['model'] == 'opus'
        assert following['run']['id'] != str(blocked.id)


async def test_one_run_falls_back_between_models_on_the_same_executor(
    database_url: str,
    redis_url: str,
) -> None:
    from app.contracts.runs import ExecutorSelection
    from app.features.runs.repositories.repository import RunRepository

    executor = _EXECUTORS[50]
    opus = ExecutorSelection(executor=executor, model='opus')
    sonnet = ExecutorSelection(executor=executor, model='sonnet')
    async with _live(database_url, redis_url) as live:
        h = live.h
        run = await h.create(executor, executors=(opus, sonnet), max_attempts=4)
        first = (await h.claim(executor)).json()
        assert first['attempt']['model'] == 'opus'
        await live.fail(first, reason='rate_limited', scope='model', retry_after=600)
        second = (await h.claim(executor)).json()
        assert second['run']['id'] == str(run.id)
        assert second['attempt']['model'] == 'sonnet'
        detail = await h.service.get(ADMIN, run.id)
        assert [attempt.model for attempt in detail.attempts] == ['opus', 'sonnet']
        async with h.database.session() as session:
            repository = RunRepository(session, GUIDManager())
            held = await repository.holding(
                UUID(second['attempt']['id']),
                second['token'],
            )
            assert held is not None
            assert held[0].model == 'sonnet'
            route = await repository.route(
                UUID(second['attempt']['id']),
                second['token'],
            )
            assert route is not None
            assert route[0] == sonnet


@pytest.mark.usefixtures('_migrated')
@pytest.mark.parametrize('existing', [False, True])
async def test_claim_snapshot_excludes_a_new_cooled_model(
    database_url: str,
    redis_url: str,
    monkeypatch: pytest.MonkeyPatch,
    existing: bool,
) -> None:

    from app.contracts.runs import ExecutorSelection, ExecutorTarget
    from app.features.runs.repositories.repository import RunRepository

    executor = _EXECUTORS[18 + existing]
    cooled = ExecutorSelection(executor=executor, model='opus')
    checked = ExecutorSelection(executor=executor, model='sonnet')
    async with _live(database_url, redis_url) as live:
        h = live.h
        assert isinstance(h.service, RunService)
        await h.service.cooldowns.cool(
            executor,
            live.clock.now() + timedelta(minutes=5),
            live.clock.now(),
            model='opus' if existing else None,
        )
        known = await h.create(executor, executors=(checked,)) if existing else None
        original = RunRepository.claim_targets
        inserted = []

        async def snapshot(
            repository: RunRepository,
            offered: Sequence[str],
        ) -> list[ExecutorTarget]:
            targets = await original(repository, offered)
            if not inserted:
                inserted.append(
                    await h.create(executor, executors=(cooled,), priority=100),
                )
            return targets

        monkeypatch.setattr(RunRepository, 'claim_targets', snapshot)
        response = await h.claim(executor)
        if known is None:
            assert response.status_code == 204
        else:
            assert response.json()['run']['id'] == str(known.id)
            assert response.json()['attempt']['model'] == 'sonnet'


@pytest.mark.usefixtures('_migrated')
async def test_a_topic_of_a_conversation_has_a_workspace_of_its_own(
    database_url: str,
) -> None:
    executor = _EXECUTORS[51]
    async with _harness(database_url) as h:
        chat = uuid4().hex

        async def queue(**extra: object) -> httpx2.Response:
            spec = {'kind': 'dev', 'executors': [executor], **extra}
            return await h.client.post('/v1/runs', headers=_ALICE, json=spec)

        runs = [
            (await queue(conversation=chat, thread_key=topic)).json()
            for topic in ('', 'plants', 'plants', 'trips')
        ]
        keys = [run['workspace_key'] for run in runs]
        assert keys[1] == keys[2]
        assert len(set(keys)) == 3
        assert (await queue(thread_key='plants')).status_code == 422

        # NOTE: the second run of a topic waits for the first, other topics do not
        claimed = [await h.claim(executor) for _ in range(4)]
        assert [answer.status_code for answer in claimed] == [201, 201, 201, 204]


@pytest.mark.usefixtures('_migrated')
async def test_a_claim_that_meets_a_locked_chat_looks_again_soon(
    database_url: str,
) -> None:
    executor = _EXECUTORS[74]
    async with _harness(database_url) as h:
        run = await h.create(executor, origin=('doraemon', uuid4().hex))
        loop = asyncio.get_running_loop()
        async with h.database.transaction() as session:
            assert run.chat_id is not None
            await lock_chats(session, [run.chat_id])
            pending = asyncio.create_task(h.claim(executor, wait=4))
            await asyncio.sleep(0.5)
            assert not pending.done()
        freed = loop.time()
        # NOTE: no NOTIFY tells a waiting runner that the lock is gone
        assert (await pending).json()['run']['id'] == str(run.id)
        assert loop.time() - freed < 2


@pytest.mark.usefixtures('_migrated')
async def test_a_lost_redis_reply_cannot_repeat_a_runner_delta(
    database_url: str,
    redis_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executor = _EXECUTORS[38]
    async with _live(database_url, redis_url) as live:
        h = live.h
        spec = {'kind': 'dev', 'executors': [executor], 'conversation': uuid4().hex}
        run = (await h.client.post('/v1/runs', headers=_ALICE, json=spec)).json()
        claimed = (await h.claim(executor)).json()
        path = f'/v1/attempts/{claimed["attempt"]["id"]}/events'
        bearer = {'Authorization': f'Bearer {claimed["token"]}'}
        batch = {'events': [{'seq': 1, 'event': 'delta', 'data': {'text': 'one'}}]}
        append = RedisReplayStore.append

        async def lost(
            self: RedisReplayStore,
            identifier: str,
            token: str,
            frame: str,
            ending: str,
            checkpoint: RunCheckpoint | None = None,
        ) -> int:
            assert await append(self, identifier, token, frame, ending, checkpoint) == 1
            raise ConnectionError

        with monkeypatch.context() as patch:
            patch.setattr(RedisReplayStore, 'append', lost)
            await h.client.post(path, headers=bearer, json=batch)
        again = await h.client.post(path, headers=bearer, json=batch)
        assert again.json() == {'accepted': 1}
        await h.report(claimed['attempt']['id'], claimed['token'], status='succeeded')
        whole = await h.client.get(
            f'/v1/runs/{run["id"]}/events',
            headers={**_ALICE, 'Accept': 'text/event-stream'},
        )
        assert [name for _, name, _ in _frames(whole.text)] == [
            'attempt',
            'delta',
            'done',
        ]


@pytest.mark.usefixtures('_migrated')
async def test_two_publishers_racing_on_one_runner_sequence_agree(
    database_url: str,
    redis_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executor = _EXECUTORS[38]
    async with _live(database_url, redis_url) as live:
        h = live.h
        spec = {'kind': 'dev', 'executors': [executor], 'conversation': uuid4().hex}
        run = (await h.client.post('/v1/runs', headers=_ALICE, json=spec)).json()
        claimed = (await h.claim(executor)).json()
        path = f'/v1/attempts/{claimed["attempt"]["id"]}/events'
        bearer = {'Authorization': f'Bearer {claimed["token"]}'}
        seq = 2**53
        batch = {'events': [{'seq': seq, 'event': 'delta', 'data': {'text': 'one'}}]}
        append = RedisReplayStore.append
        both = asyncio.Barrier(2)

        async def racing(
            self: RedisReplayStore,
            identifier: str,
            token: str,
            frame: str,
            ending: str,
            checkpoint: RunCheckpoint | None = None,
        ) -> int:
            await asyncio.wait_for(both.wait(), 5)
            return await append(self, identifier, token, frame, ending, checkpoint)

        with monkeypatch.context() as patch:
            patch.setattr(RedisReplayStore, 'append', racing)
            replies = await asyncio.gather(
                *(h.client.post(path, headers=bearer, json=batch) for _ in range(2)),
            )
        assert [r.json() for r in replies] == [{'accepted': seq}] * 2
        following = {
            'events': [{'seq': seq + 1, 'event': 'delta', 'data': {'text': 'two'}}],
        }
        assert (await h.client.post(path, headers=bearer, json=following)).json() == {
            'accepted': seq + 1,
        }
        await h.report(claimed['attempt']['id'], claimed['token'], status='succeeded')
        whole = await h.client.get(
            f'/v1/runs/{run["id"]}/events',
            headers={**_ALICE, 'Accept': 'text/event-stream'},
        )
        assert [
            data['text'] for _, name, data in _frames(whole.text) if name == 'delta'
        ] == ['one', 'two']
