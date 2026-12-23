from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

import pytest
from pydantic import JsonValue
from sqlalchemy import update

from app.contracts.runs import RunOrigin
from app.features.conversations.providers import (
    ConversationRepository,
    EventDraft,
    EventSessionRepository,
)
from app.features.runs.entities import ADMIN, Run, RunSpec
from app.features.runs.sources.sqlalchemy import AgentRunRecord
from lib.guid import GUIDManager
from tests.integration.app.features.runs.test_run_queue_pg import _EXECUTORS
from tests.integration.app.features.runs.test_runs_pg import Live, _live

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures('_migrated')]

_LOST = {'reason': 'session_lost', 'error': 'no conversation found with that id'}


@dataclass
class Chat:
    """A chat whose first question was answered in the session that is about to be lost."""

    live: Live
    origin: RunOrigin
    conversation: UUID

    async def stored(self, executor: str) -> str | None:
        async with self.live.h.database.session() as session:
            found = await EventSessionRepository(session, GUIDManager()).read(
                self.conversation,
                'scout',
                executor,
            )
        return None if found is None else found.external_session_id

    async def store(self, executor: str, external: str, through: int = 2) -> None:
        async with self.live.h.database.transaction() as session:
            await EventSessionRepository(session, GUIDManager()).write(
                self.conversation,
                'scout',
                executor,
                external,
                through,
            )

    async def ask(self, text: str, *executors: str) -> Run:
        """Queue the turn that answers a new question."""
        h, clock = self.live.h, self.live.clock
        async with h.database.transaction() as session:
            events = ConversationRepository(session, GUIDManager(), clock).events
            draft = EventDraft(
                author='user',
                actor_external_id='u',
                body={'text': text},
            )
            (asked,) = await events.append(self.conversation, [draft])
        payload = dict[str, JsonValue](
            {'input': text, 'first_seq': asked.seq, 'instructions': 'be brief'},
        )
        run, _ = await h.service.create(
            ADMIN,
            RunSpec(
                kind='turn',
                executors=executors,
                payload=payload,
                resumes=True,
                origin=(self.origin.channel, self.origin.chat),
                origin_scope=self.origin,
                notify='none',
                max_attempts=1,
            ),
        )
        async with h.database.transaction() as session:
            await session.execute(
                update(AgentRunRecord)
                .where(AgentRunRecord.id == run.id)
                .values(input_through_seq=asked.seq),
            )
        self.live.sync(run)
        return run

    async def claim(self, executor: str) -> dict[str, Any]:
        answer = await self.live.h.claim(executor)
        assert answer.status_code == 201
        return answer.json()


@asynccontextmanager
async def _chat(database_url: str, redis_url: str) -> AsyncGenerator[Chat]:
    async with _live(database_url, redis_url) as live:
        origin = RunOrigin(
            agent='scout',
            actor='u',
            channel='doraemon',
            chat=uuid4().hex,
        )
        async with live.h.database.transaction() as session:
            chats = ConversationRepository(session, GUIDManager(), live.clock)
            chat = await chats.get_or_create(origin.channel, origin.chat)
            assert chat.event_conversation_id is not None
            await chats.events.append(
                chat.event_conversation_id,
                [
                    EventDraft(
                        author='user',
                        actor_external_id='u',
                        body={'text': 'my cat is Mochi'},
                    ),
                    EventDraft(
                        author='agent',
                        agent='scout',
                        body={'text': 'nice name', 'complete': True},
                    ),
                ],
            )
        yield Chat(live, origin, chat.event_conversation_id)


async def test_a_lost_session_starts_again_from_the_full_history(
    database_url: str,
    redis_url: str,
) -> None:
    executor = _EXECUTORS[66]
    async with _chat(database_url, redis_url) as chat:
        await chat.store(executor, 'S')
        run = await chat.ask('what is my cat called?', executor)
        first = await chat.claim(executor)
        assert first['run']['payload']['session'] == 'S'
        assert 'Mochi' not in first['run']['payload']['prompt']

        lost = await chat.live.fail(first, **_LOST)
        assert lost == {'attempt': 'failed', 'run': 'queued'}
        assert await chat.stored(executor) is None
        # NOTE: a runner that lost the answer sends the same result again
        assert await chat.live.fail(first, **_LOST) == lost

        again = await chat.claim(executor)
        assert again['run']['id'] == str(run.id)
        assert again['attempt']['number'] == 2
        assert again['run']['max_attempts'] == 2
        payload = again['run']['payload']
        assert payload['session'] is None
        assert payload['sessions'] == {executor: None}
        assert payload['instructions'] == 'be brief'
        assert payload['prompt'].count('Mochi') == 1
        assert 'nice name' in payload['prompt']
        assert payload['prompt'].count('what is my cat called?') == 1

        resent = await chat.live.fail(first, **_LOST)
        assert resent == {'attempt': 'failed', 'run': 'running'}
        done = await chat.live.h.report(
            again['attempt']['id'],
            again['token'],
            status='succeeded',
            output={'text': 'Mochi', 'session': 'T'},
        )
        assert done.json() == {'attempt': 'succeeded', 'run': 'succeeded'}
        assert await chat.stored(executor) == 'T'


async def test_a_run_starts_again_only_once(database_url: str, redis_url: str) -> None:
    first, second = _EXECUTORS[67], _EXECUTORS[68]
    async with _chat(database_url, redis_url) as chat:
        await chat.store(first, 'S')
        await chat.store(second, 'gone as well')
        run = await chat.ask('what is my cat called?', first, second)
        await chat.live.fail(await chat.claim(first), **_LOST)

        # NOTE: no stored session is offered again, so another lost one cannot follow it
        again = await chat.claim(first)
        assert again['run']['payload']['sessions'] == {first: None, second: None}
        ended = await chat.live.fail(again, **_LOST)
        assert ended == {'attempt': 'failed', 'run': 'failed'}
        assert await chat.live.h.state(run.id) == ('failed', _LOST['error'], True)
        assert (await chat.live.h.claim(first)).status_code == 204

        await chat.ask('and now?', first)
        fresh = (await chat.claim(first))['run']['payload']
        assert fresh['session'] is None
        assert 'Mochi' in fresh['prompt']


@pytest.mark.parametrize('begun', ['event', 'steer'])
async def test_an_attempt_that_had_begun_its_work_is_not_repeated(
    database_url: str,
    redis_url: str,
    begun: str,
) -> None:
    executor = _EXECUTORS[69]
    async with _chat(database_url, redis_url) as chat:
        await chat.store(executor, 'S')
        run = await chat.ask('tidy up', executor)
        claimed = await chat.claim(executor)
        attempt = f'/v1/attempts/{claimed["attempt"]["id"]}'
        headers = {'Authorization': f'Bearer {claimed["token"]}'}
        h = chat.live.h
        if begun == 'event':
            event = {'seq': 1, 'event': 'delta', 'data': {'text': 'on it'}}
            body = {'events': [event]}
            seen = await h.client.post(f'{attempt}/events', headers=headers, json=body)
            assert seen.json() == {'accepted': 1}
        else:
            steer = await h.service.steer(ADMIN, run.id, 'only the desk')
            body = {'consumed': [str(steer.id)]}
            seen = await h.client.put(f'{attempt}/lease', headers=headers, json=body)
            assert seen.json()['steers'] == []

        ended = await chat.live.fail(claimed, **_LOST)
        assert ended == {'attempt': 'failed', 'run': 'failed'}
        assert await chat.stored(executor) is None


async def test_a_cancelled_run_stays_cancelled(
    database_url: str,
    redis_url: str,
) -> None:
    executor = _EXECUTORS[70]
    async with _chat(database_url, redis_url) as chat:
        await chat.store(executor, 'S')
        run = await chat.ask('tidy up', executor)
        claimed = await chat.claim(executor)
        await chat.live.h.service.cancel(ADMIN, run.id)

        ended = await chat.live.fail(claimed, **_LOST)
        assert ended == {'attempt': 'failed', 'run': 'cancelled'}
        assert await chat.stored(executor) is None


async def test_a_session_stored_meanwhile_is_kept(
    database_url: str,
    redis_url: str,
) -> None:
    executor = _EXECUTORS[71]
    async with _chat(database_url, redis_url) as chat:
        await chat.store(executor, 'S')
        await chat.ask('tidy up', executor)
        claimed = await chat.claim(executor)
        await chat.store(executor, 'newer', through=3)

        lost = await chat.live.fail(claimed, **_LOST)
        assert lost == {'attempt': 'failed', 'run': 'queued'}
        assert await chat.stored(executor) == 'newer'


async def test_a_session_the_caller_chose_is_not_replaced(
    database_url: str,
    redis_url: str,
) -> None:
    executor = _EXECUTORS[72]
    async with _live(database_url, redis_url) as live:
        payload = {'prompt': 'go on', 'session': 'mine'}
        run = await live.h.create(executor, payload=payload, max_attempts=3)
        live.sync(run)
        claimed = (await live.h.claim(executor)).json()
        assert claimed['run']['payload']['session'] == 'mine'

        ended = await live.fail(claimed, **_LOST, retry_after=0)
        assert ended == {'attempt': 'failed', 'run': 'failed'}
        assert await live.h.state(run.id) == ('failed', _LOST['error'], True)


async def test_a_reason_huginn_does_not_know_leaves_the_attempt_running(
    database_url: str,
    redis_url: str,
) -> None:
    executor = _EXECUTORS[73]
    async with _live(database_url, redis_url) as live:
        live.sync(await live.h.create(executor))
        claimed = (await live.h.claim(executor)).json()
        attempt, token = claimed['attempt']['id'], claimed['token']
        unknown = await live.h.report(
            attempt,
            token,
            status='failed',
            reason='lunch_break',
            error='x',
        )
        assert unknown.status_code == 422
        assert (await live.h.renew(attempt, token)).status_code == 200

        plain = await live.fail(claimed, error='x')
        assert plain == {'attempt': 'failed', 'run': 'failed'}
