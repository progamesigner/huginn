from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import override

import httpx2
from fastapi import FastAPI
from pydantic import SecretStr

from app.contracts.channels import ChannelReplyContract, ReplyArtifact, TurnEnding
from app.contracts.runs import ExecutorSelection, RunOrigin
from app.core.config.llm import ProviderConfig
from app.core.config.providers import PROVIDERS, ProviderConfigList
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
from app.features.agents.entities import TurnPlan, TurnRequest
from app.features.auth.config import (
    API_KEYS,
    ApiKeyConfig,
    ApiKeyConfigList,
    ApiKeyRunsConfig,
    ApiKeyToolsConfig,
)
from app.features.blobs.config import BLOBS, BlobsConfig
from app.features.blobs.contracts import BlobServiceContract
from app.features.channels.config import TRANSCRIPTION, TranscriptionConfig
from bin.server import build
from lib.router import RouterContract
from tests.helpers.blobs import MemoryBlobs
from tests.helpers.redis import FakeClient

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
    async def plan(self, request: TurnRequest) -> TurnPlan:
        selection = request.policy.selection
        agent = request.policy.agent or (selection.fallback if selection else None)
        assert agent is not None
        return TurnPlan(
            request=request,
            origin=RunOrigin(
                agent=agent,
                actor=request.prompts[0].actor,
                channel=request.channel,
                chat=request.chat,
            ),
            timeout_s=60,
        )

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
        ex: int | None = None,
        get: bool = False,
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
            DEFAULTS.key: DefaultsConfig(model='openai/gpt-5-mini'),
            BLOBS.key: BlobsConfig(),
            TRANSCRIPTION.key: TranscriptionConfig(),
        },
    )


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


@asynccontextmanager
async def blob_client(
    config: HuginnConfig,
    blobs: BlobServiceContract | None = None,
) -> AsyncGenerator[httpx2.AsyncClient]:
    application = build()
    with (
        application.use(HuginnConfig, config),
        application.use(BlobServiceContract, blobs or MemoryBlobs()),
    ):
        app = application.resolve(RouterContract).app
        assert isinstance(app, FastAPI)
        app.state.container = application
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app),
            base_url='http://huginn',
        ) as client:
            yield client


@asynccontextmanager
async def asgi_app(
    config: HuginnConfig,
    turns: TurnServiceContract,
) -> AsyncGenerator[FastAPI]:
    from unittest.mock import AsyncMock, MagicMock

    from app.features.runs.supervisor import RunSupervisor
    from lib.mcp import MCPClientContract
    from lib.redis import RedisContract
    from tests.helpers.redis import make_redis

    application = build()
    with (
        application.use(BlobServiceContract, MemoryBlobs()),
        application.use(HuginnConfig, config),
        application.use(RedisContract, make_redis(FakeClient())),
        application.use(TurnServiceContract, turns),
        application.use(MCPClientContract, MagicMock(spec=MCPClientContract)),
        application.use(RunSupervisor, AsyncMock(spec=RunSupervisor)),
    ):
        app = application.resolve(RouterContract).app
        assert isinstance(app, FastAPI)
        async with app.router.lifespan_context(app):
            yield app


def model_config(*, runner: bool = False) -> HuginnConfig:
    key = api_key(agent='scout', agents=('scout',)).model_copy(
        update={
            'models': ('gateway/vendor/model', 'google/gemini-2.5-pro'),
            'runs': ApiKeyRunsConfig(executors=()),
        },
    )
    config = make_config(key)
    providers = ProviderConfigList(
        {
            'gateway': ProviderConfig(adapter='openai', api_key=SecretStr('test')),
            'google': ProviderConfig(adapter='gemini', api_key=SecretStr('test')),
        },
    )
    fallback = (
        ExecutorSelection(executor='host/tool/one')
        if runner
        else 'google/gemini-2.5-pro'
    )
    agent = (
        config.section(AGENTS)
        .root['scout']
        .model_copy(
            update={'use': ('gateway/default', fallback), 'effort': 'medium'},
        )
    )
    return replace(
        config,
        sections={
            **config.sections,
            PROVIDERS.key: providers,
            AGENTS.key: AgentConfigList({'scout': agent}),
        },
    )
