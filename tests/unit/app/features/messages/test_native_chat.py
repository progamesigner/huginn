import asyncio
import json
import secrets
from collections.abc import AsyncGenerator, MutableMapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, cast, override
from unittest.mock import AsyncMock, MagicMock

import httpx2
import pytest
from fastapi import FastAPI
from pydantic import SecretStr

from app.contracts.auth import ApiClient, ApiRouting
from app.contracts.channels import ChannelReplyContract, ReplyArtifact, TurnEnding
from app.core.channels import conversation_channel
from app.core.config.registry import HuginnConfig
from app.features.agents.config import (
    AGENTS,
    DEFAULTS,
    AgentConfig,
    AgentConfigList,
    DefaultsConfig,
    RouterConfig,
)
from app.features.agents.contracts import TurnServiceContract
from app.features.agents.entities import ShadowPolicy, TurnRequest
from app.features.auth.config import (
    API_KEYS,
    ApiKeyConfig,
    ApiKeyConfigList,
    ApiKeyToolsConfig,
)
from app.features.blobs.config import BLOBS, BlobsConfig
from app.features.blobs.contracts import BlobServiceContract
from app.features.channels.config import TRANSCRIPTION, TranscriptionConfig
from app.features.identities.contracts import IdentityResolutionServiceContract
from app.features.identities.entities import AnonymousPrincipal
from app.features.messages.entities import TextEvent, TurnEvent
from app.features.messages.handlers import ChatHandlers
from app.features.messages.replay import ReplayTurns
from app.features.messages.schemas import ChatRequest
from app.features.messages.services import PreparedTurn, _policy
from app.features.messages.store import RedisReplayStore, ReplayStore, record_name
from app.features.runs.supervisor import RunSupervisor
from bin.server import build
from lib.mcp import MCPClientContract
from lib.redis import RedisContract, RedisManager
from lib.router import RouterContract
from tests.helpers.blobs import MemoryBlobs
from tests.helpers.logging import make_logger
from tests.helpers.redis import FakeClient, MemoryReplayStore, make_redis

_PATH = '/v1/chat'
_CREDENTIAL = 'web-key'


class StreamingTurns(TurnServiceContract):
    requests: list[TurnRequest]
    answer: tuple[str, ...]
    fail: bool
    ending: TurnEnding
    artifacts: tuple[ReplyArtifact, ...]

    def __init__(
        self,
        *answer: str,
        fail: bool = False,
        ending: TurnEnding = 'complete',
        artifacts: tuple[ReplyArtifact, ...] = (),
    ) -> None:
        self.artifacts = artifacts
        self.requests = []
        self.answer = answer or ('the ', 'answer')
        self.ending = ending
        self.fail = fail

    @override
    async def handle(
        self,
        request: TurnRequest,
        reply: ChannelReplyContract,
    ) -> None:
        self.requests.append(request)
        await reply.on_routed(request.policy.agent or 'concierge')
        for fragment in self.answer:
            await reply.on_text(fragment)
        for artifact in self.artifacts:
            await reply.on_artifact(artifact)

        if self.fail:
            raise RuntimeError('the model gave up')

        if self.ending != 'complete':
            await reply.unfinished(self.ending)

        await reply.finish()


class BusyClient(FakeClient):
    @override
    async def set(
        self,
        key: str,
        value: bytes,
        *,
        nx: bool = False,
        px: int | None = None,
    ) -> bool | None:
        # NOTE: what redis answers when the key is already there and nx was asked for
        return None


def api_key(
    *,
    agents: tuple[str, ...] = ('scout', 'concierge'),
    agent: str | None = None,
    router: RouterConfig | None = None,
    tools: ApiKeyToolsConfig | None = None,
) -> ApiKeyConfig:
    return ApiKeyConfig(
        token=SecretStr(_CREDENTIAL),
        agents=agents,
        agent=agent,
        router=router,
        tools=tools,
    )


def make_config(key: ApiKeyConfig) -> HuginnConfig:
    return HuginnConfig(
        sections={
            AGENTS.key: AgentConfigList(
                {
                    'scout': AgentConfig(description='research', instructions='scout'),
                    'concierge': AgentConfig(description='chat', instructions='hello'),
                },
            ),
            API_KEYS.key: ApiKeyConfigList({'web': key}),
            DEFAULTS.key: DefaultsConfig(model='gpt-5-mini'),
            BLOBS.key: BlobsConfig(),
            TRANSCRIPTION.key: TranscriptionConfig(),
        },
    )


@asynccontextmanager
async def chat_client(
    config: HuginnConfig,
    turns: TurnServiceContract,
    redis: MagicMock | None = None,
    blobs: BlobServiceContract | None = None,
) -> AsyncGenerator[httpx2.AsyncClient]:
    application = build()
    with (
        application.use(BlobServiceContract, blobs or MemoryBlobs()),
        application.use(HuginnConfig, config),
        application.use(MCPClientContract, MagicMock(spec=MCPClientContract)),
        application.use(RedisContract, redis or make_redis(FakeClient())),
        application.use(ReplayStore, MemoryReplayStore()),
        application.use(TurnServiceContract, turns),
    ):
        app = application.resolve(RouterContract).app
        assert isinstance(app, FastAPI)
        async with app.router.lifespan_context(app):
            transport = httpx2.ASGITransport(app=app)
            async with httpx2.AsyncClient(
                transport=transport,
                base_url='http://huginn',
            ) as client:
                yield client


@asynccontextmanager
async def asgi_app(
    config: HuginnConfig,
    turns: TurnServiceContract,
    redis: RedisContract | None = None,
    store: ReplayStore | None = None,
) -> AsyncGenerator[FastAPI]:
    application = build()
    with (
        application.use(BlobServiceContract, MemoryBlobs()),
        application.use(HuginnConfig, config),
        application.use(MCPClientContract, MagicMock(spec=MCPClientContract)),
        application.use(RedisContract, redis or make_redis(FakeClient())),
        application.use(ReplayStore, store or MemoryReplayStore()),
        application.use(TurnServiceContract, turns),
        # NOTE: these tests replay turns in Redis; no database backs them for the sweep
        application.use(RunSupervisor, AsyncMock(spec=RunSupervisor)),
    ):
        app = application.resolve(RouterContract).app
        assert isinstance(app, FastAPI)
        async with app.router.lifespan_context(app):
            yield app


def scope() -> dict[str, object]:
    return {
        'type': 'http',
        'asgi': {'version': '3.0'},
        'http_version': '1.1',
        'method': 'POST',
        'scheme': 'http',
        'path': _PATH,
        'raw_path': _PATH.encode(),
        'query_string': b'',
        'root_path': '',
        'headers': [
            (b'host', b'huginn'),
            (b'content-type', b'application/json'),
            (b'authorization', f'Bearer {_CREDENTIAL}'.encode()),
        ],
        'client': ('127.0.0.1', 12345),
        'server': ('huginn', 80),
    }


def events(body: str) -> list[tuple[str, str]]:
    return [
        (
            next(
                (
                    line.removeprefix('event: ')
                    for line in frame.splitlines()
                    if line.startswith('event: ')
                ),
                '',
            ),
            next(
                (
                    line.removeprefix('data: ')
                    for line in frame.splitlines()
                    if line.startswith('data: ')
                ),
                '',
            ),
        )
        for frame in body.split('\n\n')
        if frame
    ]


async def test_a_turn_streams_its_whole_life_as_events() -> None:
    turns = StreamingTurns()

    async with chat_client(make_config(api_key(agent='scout')), turns) as client:
        response = await client.post(
            _PATH,
            headers={'Authorization': f'Bearer {_CREDENTIAL}'},
            json={'message': 'hello'},
        )

    assert response.status_code == 200
    assert response.headers['content-type'] == 'text/event-stream; charset=utf-8'
    assert [name for name, _ in events(response.text)] == [
        'opened',
        'routed',
        'delta',
        'delta',
        'done',
    ]


async def test_a_turn_that_stopped_short_says_so_before_it_is_done() -> None:
    turns = StreamingTurns(ending='timeout')

    async with chat_client(make_config(api_key(agent='scout')), turns) as client:
        response = await client.post(
            _PATH,
            headers={'Authorization': f'Bearer {_CREDENTIAL}'},
            json={'message': 'hello'},
        )

    named = events(response.text)
    assert [name for name, _ in named] == [
        'opened',
        'routed',
        'delta',
        'delta',
        'unfinished',
        'done',
    ]
    assert json.loads(dict(named)['unfinished']) == {'ending': 'timeout'}


async def test_native_request_forwards_max_completion_tokens() -> None:
    turns = StreamingTurns()

    async with chat_client(make_config(api_key(agent='scout')), turns) as client:
        response = await client.post(
            _PATH,
            headers={'Authorization': f'Bearer {_CREDENTIAL}'},
            json={'message': 'hello', 'max_completion_tokens': 4096},
        )

    assert response.status_code == 200
    assert turns.requests[0].max_completion_tokens == 4096


async def test_the_stream_is_not_buffered_on_the_way_out() -> None:
    # NOTE: an ingress that buffers turns a stream back into one late answer
    async with chat_client(make_config(api_key(agent='scout')), StreamingTurns()) as (
        client
    ):
        response = await client.post(
            _PATH,
            headers={'Authorization': f'Bearer {_CREDENTIAL}'},
            json={'message': 'hello'},
        )

    assert response.headers['cache-control'] == 'no-cache'
    assert response.headers['x-accel-buffering'] == 'no'


async def test_a_request_without_a_conversation_is_told_which_one_it_got() -> None:
    turns = StreamingTurns()

    async with chat_client(make_config(api_key(agent='scout')), turns) as client:
        response = await client.post(
            _PATH,
            headers={'Authorization': f'Bearer {_CREDENTIAL}'},
            json={'message': 'hello'},
        )

    opened = events(response.text)[0]
    assert opened[0] == 'opened'
    assert turns.requests[0].chat in opened[1]


async def test_a_request_may_continue_a_conversation_it_names() -> None:
    turns = StreamingTurns()

    async with chat_client(make_config(api_key(agent='scout')), turns) as client:
        await client.post(
            _PATH,
            headers={'Authorization': f'Bearer {_CREDENTIAL}'},
            json={'message': 'hello', 'conversation': 'c-1'},
        )

    assert turns.requests[0].chat == 'c-1'
    assert turns.requests[0].channel == 'web'


async def test_the_turn_is_attributed_to_the_key_that_opened_it() -> None:
    turns = StreamingTurns()

    async with chat_client(make_config(api_key(agent='scout')), turns) as client:
        await client.post(
            _PATH,
            headers={'Authorization': f'Bearer {_CREDENTIAL}'},
            json={'message': 'hello'},
        )

    prompt = turns.requests[0].prompts[0]
    assert (prompt.text, prompt.actor) == ('hello', 'client:web')


async def test_a_request_may_name_an_agent_the_key_allows() -> None:
    turns = StreamingTurns()

    async with chat_client(make_config(api_key()), turns) as client:
        response = await client.post(
            _PATH,
            headers={'Authorization': f'Bearer {_CREDENTIAL}'},
            json={'message': 'hello', 'agent': 'concierge'},
        )

    assert response.status_code == 200
    assert turns.requests[0].policy.agent == 'concierge'
    assert turns.requests[0].policy.allowed == frozenset({'scout', 'concierge'})


async def test_a_request_for_an_agent_the_key_may_not_use_is_forbidden() -> None:
    turns = StreamingTurns()

    async with chat_client(
        make_config(api_key(agents=('concierge',))),
        turns,
    ) as client:
        response = await client.post(
            _PATH,
            headers={'Authorization': f'Bearer {_CREDENTIAL}'},
            json={'message': 'hello', 'agent': 'scout'},
        )

    assert response.status_code == 403
    assert response.json()['error'] == 'FORBIDDEN_AGENT'
    assert turns.requests == []


async def test_a_key_that_pins_no_agent_and_cannot_route_is_a_bad_request() -> None:
    turns = StreamingTurns()

    async with chat_client(make_config(api_key()), turns) as client:
        response = await client.post(
            _PATH,
            headers={'Authorization': f'Bearer {_CREDENTIAL}'},
            json={'message': 'hello'},
        )

    assert response.status_code == 400
    assert response.json()['error'] == 'UNROUTABLE_REQUEST'
    assert turns.requests == []


async def test_a_key_with_a_router_leaves_the_agent_to_the_router() -> None:
    turns = StreamingTurns()
    key = api_key(
        router=RouterConfig(
            fallback='concierge',
            allowed=('scout', 'concierge'),
        ),
    )

    async with chat_client(make_config(key), turns) as client:
        response = await client.post(
            _PATH,
            headers={'Authorization': f'Bearer {_CREDENTIAL}'},
            json={'message': 'hello'},
        )

    assert response.status_code == 200
    policy = turns.requests[0].policy
    assert policy.agent is None
    assert policy.selection is not None
    assert policy.selection.fallback == 'concierge'


async def test_a_denied_tool_travels_with_the_turn() -> None:
    turns = StreamingTurns()
    key = api_key(agent='scout', tools=ApiKeyToolsConfig(deny=('dangerous-tool',)))

    async with chat_client(make_config(key), turns) as client:
        await client.post(
            _PATH,
            headers={'Authorization': f'Bearer {_CREDENTIAL}'},
            json={'message': 'hello'},
        )

    assert turns.requests[0].denied_tools == frozenset({'dangerous-tool'})


async def test_an_unauthenticated_request_never_reaches_a_turn() -> None:
    turns = StreamingTurns()

    async with chat_client(make_config(api_key(agent='scout')), turns) as client:
        missing = await client.post(_PATH, json={'message': 'hello'})
        wrong = await client.post(
            _PATH,
            headers={'Authorization': 'Bearer nope'},
            json={'message': 'hello'},
        )

    assert (missing.status_code, wrong.status_code) == (401, 401)
    assert turns.requests == []


async def test_a_second_turn_on_a_busy_conversation_is_rejected() -> None:
    # NOTE: reject rather than queue -- a web client asks one question at a time, and a
    # 409 is something it can show
    turns = StreamingTurns()

    async with chat_client(
        make_config(api_key(agent='scout')),
        turns,
        make_redis(BusyClient()),
    ) as client:
        response = await client.post(
            _PATH,
            headers={'Authorization': f'Bearer {_CREDENTIAL}'},
            json={'message': 'hello', 'conversation': 'c-1'},
        )

    assert response.status_code == 409
    assert response.json()['error'] == 'CONVERSATION_BUSY'
    assert turns.requests == []


async def test_a_failure_after_the_first_token_arrives_as_an_error_event() -> None:
    # NOTE: the status line is spent by then, so the only way to say it broke is an event
    turns = StreamingTurns('half an ', fail=True)

    async with chat_client(make_config(api_key(agent='scout')), turns) as client:
        response = await client.post(
            _PATH,
            headers={'Authorization': f'Bearer {_CREDENTIAL}'},
            json={'message': 'hello'},
        )

    assert response.status_code == 200
    assert [name for name, _ in events(response.text)] == [
        'opened',
        'routed',
        'delta',
        'error',
    ]


async def test_a_client_that_hangs_up_takes_the_turn_with_it() -> None:
    # NOTE: driven as raw ASGI on purpose -- a client that stops reading is only visible
    # as an `http.disconnect` message, which httpx2's ASGI transport never sends, and the
    # whole point of this test is that the disconnect reaches the turn
    cancelled = asyncio.Event()
    delivered = asyncio.Event()

    class HangingTurns(TurnServiceContract):
        @override
        async def handle(
            self,
            request: TurnRequest,
            reply: ChannelReplyContract,
        ) -> None:
            await reply.on_text('first')
            try:
                await asyncio.sleep(30)
            finally:
                cancelled.set()

    async def receive() -> dict[str, object]:
        if not asked:
            asked.append(True)
            return {
                'type': 'http.request',
                'body': json.dumps({'message': 'hello'}).encode(),
                'more_body': False,
            }

        await delivered.wait()
        return {'type': 'http.disconnect'}

    async def send(message: MutableMapping[str, Any]) -> None:
        sent.append(message)
        if message['type'] == 'http.response.body' and b'first' in cast(
            bytes,
            message.get('body', b''),
        ):
            delivered.set()

    asked = []
    sent = []
    async with asgi_app(make_config(api_key(agent='scout')), HangingTurns()) as app:
        async with asyncio.timeout(2):
            await app(scope(), receive, send)
            await cancelled.wait()

    assert any(message['type'] == 'http.response.start' for message in sent)


async def test_a_request_with_no_message_is_rejected_before_a_turn() -> None:
    turns = StreamingTurns()

    async with chat_client(make_config(api_key(agent='scout')), turns) as client:
        response = await client.post(
            _PATH,
            headers={'Authorization': f'Bearer {_CREDENTIAL}'},
            json={'conversation': 'c-1'},
        )

    assert response.status_code == 422
    assert turns.requests == []


async def test_an_unknown_field_in_the_request_is_ignored() -> None:
    # NOTE: our own contract is tolerant on the way in, so a client that sends a field
    # we do not read still gets an answer
    turns = StreamingTurns()

    async with chat_client(make_config(api_key(agent='scout')), turns) as client:
        response = await client.post(
            _PATH,
            headers={'Authorization': f'Bearer {_CREDENTIAL}'},
            json={'message': 'hello', 'temperature': 0.7},
        )

    assert response.status_code == 200


def test_a_key_router_carries_its_decision_thresholds_to_the_turn() -> None:
    client = ApiClient(
        key='web',
        agents=frozenset({'scout'}),
        routing=ApiRouting(
            fallback='scout',
            engine='decision',
            model='jev',
            min_confidence=0.5,
            min_margin=0.25,
        ),
    )

    selection = _policy(None, client).selection

    assert selection is not None
    assert (selection.min_confidence, selection.min_margin) == (0.5, 0.25)


def test_a_key_router_carries_its_shadow_to_the_turn() -> None:
    client = ApiClient(
        key='web',
        agents=frozenset({'scout'}),
        routing=ApiRouting(
            fallback='scout',
            model='chat',
            shadow_model='jev',
            shadow_provider='gateway',
        ),
    )

    selection = _policy(None, client).selection

    assert selection is not None
    assert selection.shadow == ShadowPolicy(model='jev', provider='gateway')


@pytest.mark.parametrize('stop', [True, False])
async def test_resumable_chat_after_http_disconnect(stop: bool) -> None:
    received = asyncio.Event()
    proceed = asyncio.Event()
    stopped = asyncio.Event()
    calls = []

    class PausedTurns(TurnServiceContract):
        @override
        async def handle(
            self,
            request: TurnRequest,
            reply: ChannelReplyContract,
        ) -> None:
            calls.append(request)
            try:
                await reply.on_text('first')
                await proceed.wait()
                await reply.on_text('second')
                await reply.finish()
            finally:
                stopped.set()

    asked = False
    turn_id = ''
    cursor = ''
    owner = {'Authorization': 'Bearer web-key', 'X-Huginn-User': 'alice'}
    request_scope = scope()
    request_scope['headers'] = [
        *cast(list[tuple[bytes, bytes]], request_scope['headers']),
        (b'x-huginn-user', b'alice'),
    ]

    async def receive() -> dict[str, object]:
        nonlocal asked
        if not asked:
            asked = True
            return {
                'type': 'http.request',
                'body': b'{"message":"hi","resumable":true}',
            }
        await received.wait()
        return {'type': 'http.disconnect'}

    async def send(message: MutableMapping[str, Any]) -> None:
        nonlocal turn_id, cursor
        if message['type'] == 'http.response.start':
            assert message['status'] == 200
            turn_id = dict(message['headers'])[b'x-huginn-turn'].decode()
        elif b'first' in message.get('body', b''):
            cursor = next(
                line[4:]
                for line in message['body'].decode().splitlines()
                if line.startswith('id: ')
            )
            received.set()

    resolver = MagicMock(spec=IdentityResolutionServiceContract)
    resolver.resolve.return_value = AnonymousPrincipal(
        provider='http',
        realm='web',
        external_user_id='alice',
    )
    async with asgi_app(make_config(api_key(agent='scout')), PausedTurns()) as app:
        with app.state.container.use(IdentityResolutionServiceContract, resolver):
            async with (
                asyncio.timeout(5),
                httpx2.AsyncClient(
                    transport=httpx2.ASGITransport(app),
                    base_url='http://huginn',
                ) as client,
            ):
                await app(request_scope, receive, send)
                assert received.is_set()
                assert not stopped.is_set()
                path = f'/v1/chat/turns/{turn_id}'
                foreign = {**owner, 'X-Huginn-User': 'bob'}
                assert (
                    await client.get(path + '/events', headers=foreign)
                ).status_code == 404
                assert (
                    await client.put(path + '/cancellation', headers=foreign)
                ).status_code == 404
                if stop:
                    for _ in range(2):
                        assert (
                            await client.put(path + '/cancellation', headers=owner)
                        ).status_code == 204
                else:
                    proceed.set()
                replay = await client.get(
                    path + '/events',
                    headers={**owner, 'Last-Event-ID': cursor},
                )
                assert replay.status_code == 200
                assert [name for name, _ in events(replay.text)] == (
                    ['cancelled'] if stop else ['delta', 'done']
                )
                whole = await client.get(path + '/events', headers=owner)
                assert json.loads(events(whole.text)[0][1])['turn'] == turn_id
                assert 'first' not in replay.text
                assert stopped.is_set()
                assert len(calls) == 1


async def test_a_stopping_process_ends_its_turns_as_interrupted() -> None:
    store = MemoryReplayStore()
    registry = ReplayTurns(store, make_logger(), poll=0.01)

    async def paused() -> AsyncGenerator[TurnEvent]:
        yield TextEvent(text='first')
        await asyncio.sleep(30)

    await registry.start('turn-1', 'owner', paused())
    await registry.dispose()

    ended = await store.read('turn-1', 'owner', 0, 10)
    assert ended is not None
    assert ended.state == 'error'
    assert 'Turn interrupted' in ended.frames[-1]
    assert registry.owned == {}


@dataclass(frozen=True)
class Process:
    app: FastAPI
    client: httpx2.AsyncClient
    registry: ReplayTurns
    redis: RedisManager


class GatedTurns(TurnServiceContract):
    def __init__(self) -> None:
        self.calls = list[TurnRequest]()
        self.proceed = asyncio.Event()
        self.stopped = asyncio.Event()

    @override
    async def handle(
        self,
        request: TurnRequest,
        reply: ChannelReplyContract,
    ) -> None:
        self.calls.append(request)
        try:
            await reply.on_text('first')
            await self.proceed.wait()
            await reply.on_text('second')
            await reply.finish()
        finally:
            self.stopped.set()


# NOTE: each process has its own container and registry; only redis is shared
@asynccontextmanager
async def process(
    redis_url: str,
    turns: TurnServiceContract,
    *,
    lease: timedelta = timedelta(seconds=6),
    retention: timedelta = timedelta(seconds=300),
    capacity: int = 128,
) -> AsyncGenerator[Process]:
    redis = RedisManager({None: redis_url})
    store = RedisReplayStore(
        redis,
        capacity=capacity,
        lease=lease,
        retention=retention,
    )
    resolver = MagicMock(spec=IdentityResolutionServiceContract)
    resolver.resolve.return_value = AnonymousPrincipal(
        provider='http',
        realm='web',
        external_user_id='alice',
    )
    try:
        async with asgi_app(
            make_config(api_key(agent='scout')),
            turns,
            redis,
            store,
        ) as app:
            container = app.state.container
            with container.use(IdentityResolutionServiceContract, resolver):
                async with httpx2.AsyncClient(
                    transport=httpx2.ASGITransport(app),
                    base_url='http://huginn',
                ) as client:
                    yield Process(app, client, container.resolve(ReplayTurns), redis)
    finally:
        await redis.dispose()


# NOTE: raw ASGI again, because the request must hang up while the turn still runs
async def begin(
    node: Process,
    body: dict[str, object] | None = None,
    *,
    key: str | None = None,
) -> str:
    request_scope = scope()
    request_scope['headers'] = [
        *cast(list[tuple[bytes, bytes]], request_scope['headers']),
        (b'x-huginn-user', b'alice'),
        *([(b'idempotency-key', key.encode())] if key else []),
    ]
    payload = json.dumps({'message': 'hi', 'resumable': True, **(body or {})})
    asked = False
    started = asyncio.Event()
    turn = list[str]()

    async def receive() -> dict[str, object]:
        nonlocal asked
        if not asked:
            asked = True
            return {'type': 'http.request', 'body': payload.encode()}
        await started.wait()
        return {'type': 'http.disconnect'}

    async def send(message: MutableMapping[str, Any]) -> None:
        if message['type'] == 'http.response.start':
            assert message['status'] == 200
            turn.append(dict(message['headers'])[b'x-huginn-turn'].decode())
            started.set()

    async with asyncio.timeout(5):
        await node.app(request_scope, receive, send)
    return turn[0]


def mine(**extra: str) -> dict[str, str]:
    return {'Authorization': 'Bearer web-key', 'X-Huginn-User': 'alice', **extra}


def names(response: httpx2.Response) -> list[str]:
    return [name for name, _ in events(response.text)]


_LEASE = timedelta(milliseconds=600)
_RETENTION = timedelta(seconds=30)
_ONE = timedelta(seconds=1)


@pytest.mark.integration
async def test_a_turn_is_followed_and_cancelled_from_another_process(
    redis_url: str,
) -> None:
    turns = GatedTurns()
    async with (
        process(redis_url, turns, lease=_LEASE, retention=_RETENTION) as owner,
        process(
            redis_url,
            StreamingTurns(),
            lease=_LEASE,
            retention=_RETENTION,
        ) as other,
        asyncio.timeout(10),
    ):
        identifier = await begin(owner, {'conversation': 'shared-1'})
        path = f'/v1/chat/turns/{identifier}'
        assert identifier in owner.registry.owned
        assert identifier not in other.registry.owned

        follower = asyncio.create_task(
            other.client.get(path + '/events', headers=mine()),
        )
        await asyncio.sleep(0.3)
        assert not follower.done()
        foreign = {'X-Huginn-User': 'bob'}
        assert (
            await other.client.get(path + '/events', headers=mine(**foreign))
        ).status_code == 404
        assert (
            await other.client.put(path + '/cancellation', headers=mine(**foreign))
        ).status_code == 404

        for _ in range(2):
            stopped = await other.client.put(path + '/cancellation', headers=mine())
            assert stopped.status_code == 204
        assert turns.stopped.is_set()
        followed = await follower
        assert names(followed) == ['opened', 'delta', 'cancelled']
        # NOTE: a cursor works the same on a process that never ran the turn
        tail = await other.client.get(
            path + '/events',
            headers=mine(**{'Last-Event-ID': '2'}),
        )
        assert names(tail) == ['cancelled']
        beyond = await other.client.get(
            path + '/events',
            headers=mine(**{'Last-Event-ID': '9'}),
        )
        assert beyond.status_code == 400

        # NOTE: the conversation lock went with the turn, whichever process asked
        turns.proceed.set()
        assert await begin(other, {'conversation': 'shared-1'})
        assert len(turns.calls) == 1


@pytest.mark.integration
async def test_a_second_process_follows_a_running_turn_to_its_end(
    redis_url: str,
) -> None:
    turns = GatedTurns()
    async with (
        process(redis_url, turns, lease=_LEASE, retention=_RETENTION) as owner,
        process(
            redis_url,
            StreamingTurns(),
            lease=_LEASE,
            retention=_RETENTION,
        ) as other,
        asyncio.timeout(10),
    ):
        identifier = await begin(owner)
        follower = asyncio.create_task(
            other.client.get(f'/v1/chat/turns/{identifier}/events', headers=mine()),
        )
        await asyncio.sleep(0.3)
        turns.proceed.set()
        followed = await follower

    assert names(followed) == ['opened', 'delta', 'delta', 'done']
    assert followed.text.startswith('id: 1\n')


@pytest.mark.integration
async def test_a_retried_request_reaches_the_same_turn_from_any_process(
    redis_url: str,
) -> None:
    turns = GatedTurns()
    key = f'send-{secrets.token_hex(4)}'
    async with (
        process(redis_url, turns, lease=_LEASE, retention=_RETENTION) as first,
        process(redis_url, turns, lease=_LEASE, retention=_RETENTION) as second,
        asyncio.timeout(10),
    ):
        raced = await asyncio.gather(
            begin(first, key=key),
            begin(second, key=key),
        )
        assert raced[0] == raced[1]
        again = await begin(second, key=key)
        assert again == raced[0]
        conflict = await first.client.post(
            '/v1/chat',
            headers=mine(**{'Idempotency-Key': key}),
            json={'message': 'something else', 'resumable': True},
        )
        assert conflict.status_code == 409
        assert conflict.json()['error'] == 'IDEMPOTENCY_CONFLICT'

        turns.proceed.set()
        whole = await second.client.get(
            f'/v1/chat/turns/{raced[0]}/events',
            headers=mine(),
        )

    assert names(whole) == ['opened', 'delta', 'delta', 'done']
    assert len(turns.calls) == 1


@pytest.mark.integration
async def test_a_turn_whose_owner_vanished_ends_without_running_again(
    redis_url: str,
) -> None:
    turns = GatedTurns()
    async with (
        process(redis_url, turns, lease=_LEASE, retention=_RETENTION) as owner,
        process(
            redis_url,
            StreamingTurns(),
            lease=_LEASE,
            retention=_RETENTION,
        ) as other,
        asyncio.timeout(10),
    ):
        key = f'gone-{secrets.token_hex(4)}'
        identifier = await begin(owner, key=key)
        lost = owner.registry.owned[identifier]
        # NOTE: a crashed process writes nothing, and its heartbeat stops with it
        lost.terminal = True
        assert lost.heart is not None
        assert lost.task is not None
        lost.heart.cancel()
        lost.task.cancel()
        await asyncio.gather(lost.task, return_exceptions=True)

        path = f'/v1/chat/turns/{identifier}'
        ended = await other.client.get(path + '/events', headers=mine())
        assert names(ended) == ['opened', 'delta', 'error']
        assert 'Turn interrupted' in ended.text
        retried = await begin(other, key=key)
        assert retried == identifier
        assert (
            await other.client.put(path + '/cancellation', headers=mine())
        ).status_code == 204
        assert len(turns.calls) == 1


@pytest.mark.integration
async def test_a_cancellation_for_a_vanished_owner_still_ends_the_turn(
    redis_url: str,
) -> None:
    turns = GatedTurns()
    async with (
        process(redis_url, turns, lease=_LEASE, retention=_RETENTION) as owner,
        process(
            redis_url,
            StreamingTurns(),
            lease=_LEASE,
            retention=_RETENTION,
        ) as other,
        asyncio.timeout(10),
    ):
        identifier = await begin(owner)
        lost = owner.registry.owned[identifier]
        lost.terminal = True
        assert lost.heart is not None
        assert lost.task is not None
        lost.heart.cancel()
        lost.task.cancel()
        await asyncio.gather(lost.task, return_exceptions=True)

        path = f'/v1/chat/turns/{identifier}'
        stopped = await other.client.put(path + '/cancellation', headers=mine())
        ended = await other.client.get(path + '/events', headers=mine())

    assert stopped.status_code == 204
    assert names(ended)[-1] == 'cancelled'


@pytest.mark.integration
async def test_a_producer_that_lost_its_lease_is_fenced_out(redis_url: str) -> None:
    turns = GatedTurns()
    async with (
        process(redis_url, turns, lease=_LEASE, retention=_RETENTION) as owner,
        process(
            redis_url,
            StreamingTurns(),
            lease=_LEASE,
            retention=_RETENTION,
        ) as other,
        asyncio.timeout(10),
    ):
        identifier = await begin(owner)
        async with owner.redis.connect() as raw:
            await raw.delete(f'huginn:turn:{identifier}:lease')

        path = f'/v1/chat/turns/{identifier}/events'
        sealed = await other.client.get(path, headers=mine())
        turns.proceed.set()
        await asyncio.wait_for(turns.stopped.wait(), 3)
        later = await other.client.get(path, headers=mine())

    assert names(sealed) == ['opened', 'delta', 'error']
    assert later.text == sealed.text
    assert owner.registry.owned == {}


@pytest.mark.integration
async def test_turns_are_capped_and_lapse_after_their_retention(
    redis_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    index = f'test:turns:{secrets.token_hex(8)}'
    monkeypatch.setattr('app.features.messages.store._INDEX', index)
    turns = GatedTurns()
    key = f'send-{secrets.token_hex(4)}'
    async with (
        process(redis_url, turns, capacity=1, lease=_LEASE, retention=_ONE) as first,
        process(
            redis_url,
            StreamingTurns(),
            capacity=1,
            lease=_LEASE,
            retention=_ONE,
        ) as second,
        asyncio.timeout(15),
    ):
        identifier = await begin(first, key=key)
        full = await second.client.post(
            '/v1/chat',
            headers=mine(),
            json={'message': 'hi', 'resumable': True},
        )
        assert (full.status_code, full.json()['error']) == (503, 'REPLAY_CAPACITY')

        # NOTE: a running turn is kept alive by its heartbeat past the retention
        await asyncio.sleep(2.5)
        turns.proceed.set()
        path = f'/v1/chat/turns/{identifier}/events'
        whole = await second.client.get(path, headers=mine())
        assert names(whole)[-1] == 'done'

        await asyncio.sleep(1.5)
        assert (await second.client.get(path, headers=mine())).status_code == 404
        async with first.redis.connect() as raw:
            assert await raw.keys(f'huginn:turn:{identifier}:*') == []
            assert await raw.zcard(index) == 0
        reused = await second.client.post(
            '/v1/chat',
            headers=mine(**{'Idempotency-Key': key}),
            json={'message': 'another', 'resumable': True},
        )
        assert reused.status_code == 200


@pytest.mark.integration
async def test_expired_preparation_cannot_replace_a_retried_turn(
    redis_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    turns = StreamingTurns()
    key = 'slow-' + secrets.token_hex(8)
    body = {'message': 'hello', 'resumable': True}
    headers = mine(**{'Idempotency-Key': key})
    waiting = asyncio.Event()
    release = asyncio.Event()
    async with (
        process(redis_url, turns, lease=_LEASE, retention=_RETENTION) as first,
        process(redis_url, turns, lease=_LEASE, retention=_RETENTION) as second,
        asyncio.timeout(10),
    ):
        handlers = cast(ChatHandlers, first.app.state.container.resolve(ChatHandlers))
        original = handlers._begin

        async def slow(ask: ChatRequest, client: ApiClient) -> PreparedTurn:
            waiting.set()
            await release.wait()
            return await original(ask, client)

        monkeypatch.setattr(handlers, '_begin', slow)
        pending = asyncio.create_task(
            first.client.post(_PATH, headers=headers, json=body),
        )
        await waiting.wait()
        owner = conversation_channel(
            ApiClient(key='web', agents=frozenset(), asserted_user='alice'),
        )
        async with first.redis.connect() as redis:
            assert await redis.pexpire(record_name(owner, key), 0)
        newer = await second.client.post(_PATH, headers=headers, json=body)
        release.set()
        late = await pending
        assert newer.status_code == 200
        assert late.status_code == 409
        retried = await second.client.post(_PATH, headers=headers, json=body)
        assert retried.headers['x-huginn-turn'] == newer.headers['x-huginn-turn']
        assert len(turns.requests) == 1
