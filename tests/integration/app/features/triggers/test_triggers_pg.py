import asyncio
import hashlib
import hmac
import json
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import override
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import httpx2
import pytest
from fastapi import FastAPI
from pydantic import HttpUrl, SecretStr
from sqlalchemy import select, update

from app.contracts.channels import (
    ActionButton,
    ChannelNotifierContract,
    ChannelReplyContract,
    MessageOptions,
    ReplyArtifact,
    SentMessage,
)
from app.contracts.runs import RUN_CHANNEL, LocalRunsContract, RunClaim
from app.core.config.exceptions import InvalidConfigError
from app.core.config.registry import HuginnConfig
from app.features.agents.contracts import TurnServiceContract, current_guidance
from app.features.agents.entities import TurnRequest, TurnScope
from app.features.blobs.contracts import BlobServiceContract
from app.features.channels.config import CHANNELS, ChannelConfig, ChannelConfigList
from app.features.conversations.sources.sqlalchemy import EventConversationRecord
from app.features.identities.contracts import IdentityResolutionServiceContract
from app.features.identities.sources.sqlalchemy import UserRecord
from app.features.runs.sources.sqlalchemy import AgentRunRecord, AgentRunSteerRecord
from app.features.triggers.callbacks import (
    CallbackParams,
    CallbackService,
    CallbackToolConfig,
    build_create_callback,
)
from app.features.triggers.config import (
    TRIGGERS,
    GitHubTriggerConfig,
    TriggersConfig,
)
from app.features.triggers.entities import CallbackSpec
from app.features.triggers.repositories.deliveries import DeliveryRepository
from app.features.triggers.services import TriggerWorker
from bin.server import build
from lib.database import DatabaseContract, DatabaseManager
from lib.guid import GUIDManager
from lib.mcp import MCPClientContract
from lib.observability import Logger
from lib.redis import RedisContract
from lib.router import RouterContract
from lib.temporal import ClockContract, Timer
from tests.helpers.blobs import MemoryBlobs
from tests.helpers.http_api import api_key, make_config
from tests.helpers.listening import listeners, listening
from tests.helpers.redis import FakeClient, make_redis

pytestmark = pytest.mark.integration

_SECRET = 'github-webhook-secret'
_BEFORE = '1' * 40
_AFTER = '2' * 40


class _FixedClock(ClockContract):
    def __init__(self, current: datetime) -> None:
        self.current = current

    @override
    def now(self) -> datetime:
        return self.current

    @override
    def timer(self) -> Timer:
        return Timer(lambda: 0.0)


class _Notes(ChannelNotifierContract):
    def __init__(self) -> None:
        self.sent = list[tuple[str, str, str]]()
        self.reactions = list[tuple[str, str, str, str]]()
        self.files = list[tuple[str, str, ReplyArtifact]]()
        self.edits = list[tuple[str, str, str, tuple[ActionButton, ...]]]()

    @override
    async def notify(
        self,
        channel: str,
        chat: str,
        text: str,
        options: MessageOptions | None = None,
        *,
        event_id: UUID | None = None,
        thread_key: str = '',
    ) -> SentMessage | None:
        self.sent.append((channel, chat, text))
        return SentMessage(external_id=f'msg:{len(self.sent)}')

    @override
    async def react(
        self,
        channel: str,
        chat: str,
        message_id: str,
        emoji: str,
    ) -> None:
        self.reactions.append((channel, chat, message_id, emoji))

    @override
    async def send_artifact(
        self,
        channel: str,
        chat: str,
        artifact: ReplyArtifact,
        *,
        thread_key: str = '',
    ) -> bool:
        self.files.append((channel, chat, artifact))
        return True

    @override
    async def edit(
        self,
        channel: str,
        chat: str,
        message_id: str,
        text: str,
        options: MessageOptions,
        *,
        event_id: UUID | None = None,
    ) -> None:
        raise NotImplementedError

    @override
    async def delete(
        self,
        channel: str,
        chat: str,
        message_id: str,
        *,
        event_id: UUID | None = None,
    ) -> None:
        raise NotImplementedError

    @override
    async def set_actions(
        self,
        channel: str,
        chat: str,
        message_id: str,
        actions: tuple[ActionButton, ...],
        *,
        event_id: UUID | None = None,
    ) -> None:
        self.edits.append((channel, chat, message_id, actions))


class _RecordingTurns(TurnServiceContract):
    def __init__(
        self,
        answer: str = 'Push reviewed.',
        hold: asyncio.Event | None = None,
    ) -> None:
        self.answer = answer
        self.requests = list[TurnRequest]()
        self.guidance = list[list[str]]()
        self.started = asyncio.Event()
        self.hold = hold

    @override
    async def handle(
        self,
        request: TurnRequest,
        reply: ChannelReplyContract,
    ) -> None:
        self.requests.append(request)
        if (source := current_guidance()) is not None:
            self.guidance.append([steer.text for steer in await source.take()])
        self.started.set()
        if self.hold is not None:
            await self.hold.wait()
        await reply.on_text(self.answer)
        await reply.finish()


@dataclass
class _Harness:
    client: httpx2.AsyncClient
    worker: TriggerWorker
    turns: _RecordingTurns
    notes: _Notes
    clock: _FixedClock


def _config() -> HuginnConfig:
    base = make_config(api_key())
    channels = ChannelConfigList({'support_bot': ChannelConfig(kind='custom')})
    triggers = TriggersConfig(
        {
            'repo_a': GitHubTriggerConfig(
                kind='github',
                secret=SecretStr(_SECRET),
                repository='acme/alpha',
                agent='scout',
                channel='support_bot',
                chat='42',
                session='shared',
            ),
            'repo_b': GitHubTriggerConfig(
                kind='github',
                secret=SecretStr('other-secret'),
                repository='acme/beta',
                agent='scout',
                channel='support_bot',
                chat='99',
                session='per_delivery',
            ),
        },
    )
    return HuginnConfig(
        sections={
            **base.sections,
            CHANNELS.key: channels,
            TRIGGERS.key: triggers,
        },
    )


def _sign(body: bytes, secret: str = _SECRET) -> str:
    digest = hmac.digest(secret.encode(), body, 'sha256').hex()
    return f'sha256={digest}'


@asynccontextmanager
async def _harness(database_url: str) -> AsyncGenerator[_Harness]:
    database = DatabaseManager({None: database_url})
    clock = _FixedClock(datetime(2026, 12, 9, 1, 0, tzinfo=UTC))
    turns = _RecordingTurns()
    notes = _Notes()
    application = build()
    with (
        application.use(DatabaseContract, database),
        application.use(BlobServiceContract, MemoryBlobs()),
        application.use(HuginnConfig, _config()),
        application.use(MCPClientContract, MagicMock(spec=MCPClientContract)),
        application.use(RedisContract, make_redis(FakeClient())),
        application.use(ClockContract, clock),
        application.use(TurnServiceContract, turns),
        application.use(ChannelNotifierContract, notes),
    ):
        worker = TriggerWorker(
            lambda: False,
            lambda: database,
            lambda: turns,
            lambda: notes,
            lambda: application.resolve(LocalRunsContract),
            clock,
            application.resolve(Logger),
            identities=lambda: application.resolve(IdentityResolutionServiceContract),
            watch=0.05,
        )
        with application.use(TriggerWorker, worker):
            app = application.resolve(RouterContract).app
            assert isinstance(app, FastAPI)
            async with (
                app.router.lifespan_context(app),
                httpx2.AsyncClient(
                    transport=httpx2.ASGITransport(app),
                    base_url='http://huginn',
                ) as client,
            ):
                yield _Harness(client, worker, turns, notes, clock)


def test_trigger_config_validates_agents_and_channels_without_hardcoding_telegram() -> (
    None
):
    config = _config()
    assert TRIGGERS.validate is not None
    TRIGGERS.validate(config)

    bad_agent = HuginnConfig(
        sections={
            **config.sections,
            TRIGGERS.key: TriggersConfig(
                {
                    'broken': GitHubTriggerConfig(
                        kind='github',
                        secret=SecretStr('s'),
                        repository='acme/alpha',
                        agent='missing',
                        channel='support_bot',
                        chat='1',
                    ),
                },
            ),
        },
    )
    with pytest.raises(InvalidConfigError, match=r'triggers\.broken\.agent'):
        TRIGGERS.validate(bad_agent)

    bad_channel = HuginnConfig(
        sections={
            **config.sections,
            TRIGGERS.key: TriggersConfig(
                {
                    'broken': GitHubTriggerConfig(
                        kind='github',
                        secret=SecretStr('s'),
                        repository='acme/alpha',
                        agent='scout',
                        channel='missing',
                        chat='1',
                    ),
                },
            ),
        },
    )
    with pytest.raises(InvalidConfigError, match=r'triggers\.broken\.channel'):
        TRIGGERS.validate(bad_channel)


@pytest.mark.usefixtures('_migrated')
async def test_named_github_triggers_verify_deduplicate_and_process(
    database_url: str,
) -> None:
    payload = json.dumps(
        {
            'repository': {'full_name': 'acme/alpha'},
            'ref': 'refs/heads/main',
            'before': _BEFORE,
            'after': _AFTER,
        },
    ).encode()
    delivery = str(uuid4())
    headers = {
        'x-github-event': 'push',
        'x-github-delivery': delivery,
        'x-hub-signature-256': _sign(payload),
    }

    async with _harness(database_url) as h:
        missing = await h.client.post('/webhooks/github/unknown', content=payload)
        assert missing.status_code == 404

        bad_sig = await h.client.post(
            '/webhooks/github/repo_a',
            content=payload,
            headers={**headers, 'x-hub-signature-256': 'sha256=deadbeef'},
        )
        assert bad_sig.status_code == 401

        ignored_event = await h.client.post(
            '/webhooks/github/repo_a',
            content=payload,
            headers={**headers, 'x-github-event': 'ping'},
        )
        assert ignored_event.status_code == 204

        accepted = await h.client.post(
            '/webhooks/github/repo_a',
            content=payload,
            headers=headers,
        )
        assert accepted.status_code == 202

        # Duplicate delivery id is accepted idempotently without queueing twice
        duplicate = await h.client.post(
            '/webhooks/github/repo_a',
            content=payload,
            headers=headers,
        )
        assert duplicate.status_code == 202

        # First process() runs the agent turn in the shared (channel, chat) conversation
        assert await h.worker.process() is True
        assert len(h.turns.requests) == 1
        req = h.turns.requests[0]
        assert (req.channel, req.chat, req.policy.agent) == (
            'support_bot',
            '42',
            'scout',
        )
        assert 'acme/alpha' in req.prompts[0].text
        assert h.notes.sent == []

        # Second process() delivers the answer to the configured channel and chat
        assert await h.worker.process() is True
        assert h.notes.sent == [('support_bot', '42', 'Push reviewed.')]

        # Queue is now empty
        assert await h.worker.process() is False

        # per_delivery session isolates the turn conversation
        beta_payload = json.dumps(
            {
                'repository': {'full_name': 'acme/beta'},
                'ref': 'refs/heads/main',
                'before': _BEFORE,
                'after': _AFTER,
            },
        ).encode()
        beta_delivery = str(uuid4())
        beta_res = await h.client.post(
            '/webhooks/github/repo_b',
            content=beta_payload,
            headers={
                'x-github-event': 'push',
                'x-github-delivery': beta_delivery,
                'x-hub-signature-256': _sign(beta_payload, 'other-secret'),
            },
        )
        assert beta_res.status_code == 202
        assert await h.worker.process() is True
        assert (h.turns.requests[1].channel, h.turns.requests[1].chat) == (
            'trigger:repo_b',
            beta_delivery,
        )
        assert await h.worker.process() is True
        assert h.notes.sent[-1] == ('support_bot', '99', 'Push reviewed.')
        assert hashlib.sha256(beta_payload).hexdigest()


@pytest.mark.usefixtures('_migrated')
async def test_an_agent_hands_out_a_callback_that_brings_the_call_back_to_its_chat(
    database_url: str,
) -> None:
    async with _harness(database_url) as h:
        database = DatabaseManager({None: database_url})
        try:
            tool = build_create_callback(
                CallbackService(database, GUIDManager(), h.clock),
                h.clock,
                CallbackToolConfig(
                    kind='create_callback',
                    base_url=HttpUrl('https://huginn.example'),
                    max_uses=2,
                ),
                TurnScope(actor='u', agent='scout', channel='support_bot', chat='77'),
            )
            refused = await tool.run(CallbackParams(max_uses=3))
            answer = await tool.run(
                CallbackParams(note='deploy of v2', expires_in_s=3600),
            )
        finally:
            await database.dispose()
        assert refused == 'A callback may accept at most 2 calls.'
        url = answer.split()[2]
        assert url.startswith('https://huginn.example/v1/callbacks/')
        assert '2026-12-09 02:00 UTC, at most 1 time(s)' in answer

        path = url.removeprefix('https://huginn.example')
        called = await h.client.post(path, content=b'{"status": "deployed"}')
        again = await h.client.post(path, content=b'{"status": "again"}')
        assert (called.status_code, again.status_code) == (202, 404)

        assert await h.worker.process() is True
        [request] = h.turns.requests
        assert (request.channel, request.chat, request.policy.agent) == (
            'support_bot',
            '77',
            'scout',
        )
        assert 'deployed' in request.prompts[0].text
        assert 'deploy of v2' in request.prompts[0].text
        assert await h.worker.process() is True
        assert h.notes.sent == [('support_bot', '77', 'Push reviewed.')]


async def _called_run(
    h: _Harness,
    database: DatabaseManager,
    chat: str,
    denied: tuple[str, ...] = (),
    participants: tuple[str, ...] = (),
) -> UUID:
    """A callback the agent handed out, called once, as the run it queued."""
    issued = await CallbackService(database, GUIDManager(), h.clock).issue(
        CallbackSpec(
            agent='scout',
            channel='support_bot',
            chat=chat,
            expires_at=h.clock.now() + timedelta(hours=1),
            denied_tools=denied,
            participants=participants,
        ),
    )
    assert (await h.client.post(issued.path, content=b'ping')).status_code == 202
    async with database.session() as session:
        run = await session.scalar(
            select(AgentRunRecord.id).where(AgentRunRecord.callback_id == issued.id),
        )
    assert run is not None
    return run


@pytest.mark.usefixtures('_migrated')
async def test_a_callback_keeps_the_denials_of_the_turn_that_made_it(
    database_url: str,
) -> None:
    async with _harness(database_url) as h:
        database = DatabaseManager({None: database_url})
        try:
            await _called_run(h, database, '80', ('mcp__mail__send',), ('a', 'b'))
            assert await h.worker.process() is True
            [request] = h.turns.requests
            assert request.denied_tools == {'mcp__mail__send'}
            assert request.participants == ('a', 'b')
            assert 'denied_tools' not in request.prompts[0].text
            # NOTE: deliver the answer too, so no work is left for the next test
            assert await h.worker.process() is True
        finally:
            await database.dispose()


@pytest.mark.usefixtures('_migrated')
async def test_an_api_run_takes_its_steers_and_stops_once_cancelled(
    database_url: str,
) -> None:
    async with _harness(database_url) as h:
        database = DatabaseManager({None: database_url})
        try:
            steered = await _called_run(h, database, '78')
            async with database.transaction() as session:
                session.add(
                    AgentRunSteerRecord(
                        id=uuid4(),
                        agent_run_id=steered,
                        text='use the v2 API',
                    ),
                )
            assert await h.worker.process() is True
            assert h.turns.guidance == [['use the v2 API']]
            async with database.session() as session:
                consumed = await session.scalar(
                    select(AgentRunSteerRecord.consumed_at).where(
                        AgentRunSteerRecord.agent_run_id == steered,
                    ),
                )
            assert consumed is not None
            assert await h.worker.process() is True

            stopped = await _called_run(h, database, '79')
            h.turns.started.clear()
            h.turns.hold = asyncio.Event()
            working = asyncio.create_task(h.worker.process())
            await asyncio.wait_for(h.turns.started.wait(), 5)
            async with database.transaction() as session:
                await session.execute(
                    update(AgentRunRecord)
                    .where(AgentRunRecord.id == stopped)
                    .values(status='cancelled', finished_at=h.clock.now()),
                )
            assert await asyncio.wait_for(working, 5) is True
            assert not h.turns.hold.is_set()
            assert await h.worker.process() is False
            assert h.notes.sent == [('support_bot', '78', 'Push reviewed.')]
        finally:
            await database.dispose()


@pytest.mark.usefixtures('_migrated')
async def test_a_queued_api_run_wakes_the_idle_worker_before_its_poll(
    database_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _harness(database_url) as h:
        database = DatabaseManager({None: database_url})
        h.worker.enabled = lambda: True
        monkeypatch.setattr('app.features.triggers.services.POLL', 3600)
        idle = asyncio.Event()
        wait = h.worker.queued.wait

        async def waiting() -> bool:
            idle.set()
            try:
                return await wait()
            finally:
                idle.clear()

        monkeypatch.setattr(h.worker.queued, 'wait', waiting)
        try:
            before = await listeners(database, RUN_CHANNEL)
            await h.worker.start()
            await listening(database, RUN_CHANNEL, before + 1)
            while not idle.is_set():
                await asyncio.wait_for(idle.wait(), 5)
            h.turns.started.clear()
            await _called_run(h, database, '80')
            # Only NOTIFY can wake the idle worker; DB latency is outside the poll assertion.
            await asyncio.wait_for(h.turns.started.wait(), 10)
        finally:
            await h.worker.dispose()
            await database.dispose()


@pytest.mark.usefixtures('_migrated')
async def test_a_callback_turn_speaks_for_the_person_who_handed_it_out(
    database_url: str,
) -> None:
    async with _harness(database_url) as h:
        database = DatabaseManager({None: database_url})
        try:
            person = uuid4()
            handle = f'cb-{person.hex[:8]}'
            async with database.transaction() as session:
                session.add(
                    UserRecord(
                        id=person,
                        handle=handle,
                        display_name='Han',
                        created_at=h.clock.now(),
                        updated_at=h.clock.now(),
                    ),
                )
            issued = await CallbackService(database, GUIDManager(), h.clock).issue(
                CallbackSpec(
                    agent='scout',
                    channel='support_bot',
                    chat='81',
                    account=person,
                    expires_at=h.clock.now() + timedelta(hours=1),
                ),
            )
            assert (
                await h.client.post(issued.path, content=b'ping')
            ).status_code == 202

            assert await h.worker.process() is True
            prompt = h.turns.requests[-1].prompts[0]
            assert (prompt.account, prompt.handle) == (str(person), handle)
        finally:
            await database.dispose()


@pytest.mark.usefixtures('_migrated')
async def test_a_cancelled_trigger_run_stays_cancelled_however_its_turn_ends(
    database_url: str,
) -> None:
    async with _harness(database_url) as h:
        database = DatabaseManager({None: database_url})
        try:
            for chat, end in (('82', 'notified'), ('83', 'failed'), ('84', 'answered')):
                # NOTE: runs other tests left due would be claimed first
                while await h.worker.process():
                    pass
                run = await _called_run(h, database, chat)
                async with database.transaction() as session:
                    claimed = await DeliveryRepository(session).claim_due(
                        h.clock.now(),
                        timedelta(minutes=5),
                    )
                assert claimed is not None
                assert claimed.id == run
                assert await _status(database, run) == ('running', False)

                # NOTE: the chat cancels while the worker still holds the run
                async with database.transaction() as session:
                    await session.execute(
                        update(AgentRunRecord)
                        .where(AgentRunRecord.id == run)
                        .values(status='cancelled'),
                    )
                async with database.transaction() as session:
                    deliveries = DeliveryRepository(session)
                    if end == 'notified':
                        await deliveries.mark_notified(claimed.claim, h.clock.now())
                    elif end == 'answered':
                        now = h.clock.now()
                        await deliveries.record_answer(
                            claimed.claim,
                            'too late',
                            now,
                            now,
                        )
                    else:
                        await deliveries.record_failure(
                            claimed.claim,
                            1,
                            h.clock.now(),
                        )
                assert await _status(database, run) == ('cancelled', True)
        finally:
            await database.dispose()


@pytest.mark.usefixtures('_migrated')
async def test_a_trigger_run_whose_worker_keeps_dying_stops_after_its_attempts(
    database_url: str,
) -> None:
    async with _harness(database_url) as h:
        database = DatabaseManager({None: database_url})
        try:
            lease = timedelta(minutes=5)
            # NOTE: each claim's worker dies, so the next comes once its lease lapsed
            step = lease + timedelta(seconds=1)
            # NOTE: runs other tests left are claimed first, as far as these claims reach
            async with database.transaction() as session:
                deliveries = DeliveryRepository(session)
                while await deliveries.claim_due(h.clock.now() + 3 * step, lease):
                    pass
            run = await _called_run(h, database, '85')
            failures = []
            for lapse in range(4):
                now = h.clock.now() + step * lapse
                async with database.transaction() as session:
                    claimed = await DeliveryRepository(session).claim_due(now, lease)
                if claimed is not None:
                    assert claimed.id == run
                    failures.append(claimed.failures)
            assert failures == [0, 1, 2]
            assert await _status(database, run) == ('failed', True)
        finally:
            await database.dispose()


@pytest.mark.usefixtures('_migrated')
@pytest.mark.parametrize('end', ['answered', 'failed', 'failed for good'])
async def test_a_worker_that_lost_a_trigger_run_leaves_it_to_the_next(
    database_url: str,
    end: str,
) -> None:
    async with _harness(database_url) as h:
        database = DatabaseManager({None: database_url})
        try:
            lease, now = timedelta(minutes=5), h.clock.now()
            later = now + lease + timedelta(seconds=1)
            # NOTE: runs other tests left are claimed first, as far as these claims reach
            async with database.transaction() as session:
                while await DeliveryRepository(session).claim_due(later, lease):
                    pass
            run = await _called_run(h, database, uuid4().hex[:8])
            claims = list[RunClaim]()
            for time, failures in ((now, 0), (later, 1)):
                async with database.transaction() as session:
                    claimed = await DeliveryRepository(session).claim_due(time, lease)
                assert claimed is not None
                assert (claimed.id, claimed.failures) == (run, failures)
                claims.append(claimed.claim)
            async with database.transaction() as session:
                deliveries = DeliveryRepository(session)
                if end == 'answered':
                    await deliveries.record_answer(claims[0], 'too late', later, later)
                else:
                    most = 1 if end == 'failed for good' else 3
                    await deliveries.record_failure(
                        claims[0],
                        1,
                        later,
                        max_attempts=most,
                    )
            async with database.session() as session:
                record = await session.get(AgentRunRecord, run)
            assert record is not None
            assert (record.status, record.attempt_count) == ('running', 1)
            assert record.not_before_at == later + lease
            assert record.output is None
        finally:
            await database.dispose()


async def _status(database: DatabaseManager, run: UUID) -> tuple[str, bool]:
    async with database.session() as session:
        record = await session.get(AgentRunRecord, run)
    assert record is not None
    return record.status, record.finished_at is not None


@pytest.mark.usefixtures('_migrated')
async def test_a_callback_made_in_a_topic_answers_there(database_url: str) -> None:
    async with _harness(database_url) as h:
        database = DatabaseManager({None: database_url})
        try:
            tool = build_create_callback(
                CallbackService(database, GUIDManager(), h.clock),
                h.clock,
                CallbackToolConfig(
                    kind='create_callback',
                    base_url=HttpUrl('https://huginn.example'),
                ),
                TurnScope(
                    actor='u',
                    agent='scout',
                    channel='support_bot',
                    chat='topics',
                    thread_key='9',
                ),
            )
            answer = await tool.run(CallbackParams())
            path = answer.split()[2].removeprefix('https://huginn.example')
            assert (await h.client.post(path, content=b'done')).status_code == 202
            assert await h.worker.process() is True
            [request] = h.turns.requests
            assert (request.chat, request.thread_key) == ('topics', '9')
            assert 'thread_key' not in request.prompts[0].text
            assert await h.worker.process() is True
            async with database.session() as session:
                threads = await session.scalars(
                    select(EventConversationRecord.thread_key)
                    .join(
                        AgentRunRecord,
                        AgentRunRecord.conversation_id == EventConversationRecord.id,
                    )
                    .where(AgentRunRecord.id == request.run_id),
                )
                assert list(threads) == ['9']
        finally:
            await database.dispose()
