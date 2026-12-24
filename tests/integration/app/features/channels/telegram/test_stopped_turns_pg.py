"""A stop holds whatever the turn does, and a turn that ignores it does not keep its chat."""

import asyncio
from collections.abc import Callable, Iterator, Mapping
from typing import override
from unittest.mock import patch

import pytest
from pydantic import JsonValue
from sqlalchemy import select

from app.features.agents.services import TurnHandler
from app.features.conversations.sources.sqlalchemy import (
    ConversationRecord,
    EventConversationRecord,
    EventRecord,
)
from lib.llm import CompletionChunk, ToolCallChunk
from lib.mcp import MCPToolInfo
from tests.unit.app.features.mcp.test_bridge import FakeClient

from .test_crash_recovery_pg import _CONFIG, Bot, Model, Process, eventually, says

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures('_migrated')]

_LAB = """
  lab: {{transport: http, url: 'https://lab.example/mcp'}}
permissions:"""
_LABS = """
  labs: {{description: tests, instructions: Test., mcp: {{lab: {{allow: [wait]}}}}}}
"""


class Lab(FakeClient):
    """A server whose tool goes on through every cancellation until the test frees it."""

    def __init__(self) -> None:
        super().__init__()
        self.reached, self.free = asyncio.Event(), asyncio.Event()
        self.refusals = 0

    @override
    async def list_tools(self, server: str) -> tuple[MCPToolInfo, ...]:
        schema = dict[str, JsonValue](type='object', properties={})
        return (MCPToolInfo('wait', 'Wait for a result', schema),)

    @override
    async def call_tool(
        self,
        server: str,
        tool: str,
        arguments: Mapping[str, JsonValue],
    ) -> str:
        self.reached.set()
        while not self.free.is_set():
            try:
                await self.free.wait()
            except asyncio.CancelledError:
                self.refusals += 1
        return 'the late result'


def waits() -> tuple[CompletionChunk, ...]:
    return (ToolCallChunk(index=0, id='c1', name='mcp__lab__wait', arguments='{}'),)


@pytest.fixture(autouse=True)
def labs() -> Iterator[None]:
    config = _CONFIG.replace('\npermissions:', _LAB) + _LABS
    with patch(f'{Bot.__module__}._CONFIG', config):
        yield


@pytest.fixture
def lab() -> Lab:
    return Lab()


@pytest.fixture
def bot(database_url: str, redis_url: str, lab: Lab) -> Bot:
    return Bot(database_url, redis_url, 'labs', mcp=lab)


async def written(process: Process) -> list[tuple[str, str]]:
    async with process.database.session() as session:
        rows = await session.execute(
            select(EventRecord.kind, EventRecord.author)
            .join(
                EventConversationRecord,
                EventConversationRecord.id == EventRecord.conversation_id,
            )
            .join(
                ConversationRecord,
                ConversationRecord.id == EventConversationRecord.chat_id,
            )
            .where(ConversationRecord.channel == process.bot.name)
            .order_by(EventRecord.seq),
        )
        return [(kind, author) for kind, author in rows]


async def in_time(process: Process, happened: Callable[[], bool]) -> None:
    """Within 80 looks at the database: 8 s, or longer where the machine is that slow."""

    async def look() -> bool:
        await process.runs()
        return happened()

    await eventually(look)


async def test_a_tool_that_never_returns_does_not_keep_the_chat(
    bot: Bot,
    lab: Lab,
) -> None:
    async with bot.running(model := Model(waits(), says('Hello.'))) as process:
        try:
            await process.receive(1, 'Start the experiment')
            await in_time(process, lab.reached.is_set)
            await process.command(2, '/cancel')
            await process.receive(3, 'How are you?')
            # NOTE: at most 2 s to notice the stop and 5 s to give up on the tool
            await in_time(process, lambda: 'Hello.' in str(bot.sent))
            assert not lab.free.is_set()
            assert lab.refusals == 1
            ended = [('api', 'cancelled', True), ('api', 'succeeded', True)]
            await eventually(lambda: _is(process, ended))
            before, told = await written(process), len(bot.sent)
            assert ('tool_call', 'agent') in before
        finally:
            lab.free.set()
        await asyncio.sleep(1)
        assert await written(process) == before
        assert (len(bot.sent), len(model.requests)) == (told, 2)


async def _is(process: Process, runs: list[tuple[str, str, bool]]) -> bool:
    return await process.runs() == runs


async def test_a_stop_reaches_the_turn_without_waiting_for_the_next_look(
    bot: Bot,
) -> None:
    slow = {**(TurnHandler.__init__.__kwdefaults__ or {}), 'watch': 60.0}
    with patch.object(TurnHandler.__init__, '__kwdefaults__', slow):
        async with bot.running(model := Model()) as process:
            await process.receive(1, 'Tell me a story')
            await in_time(process, model.stuck.is_set)
            await process.command(2, '/cancel')
            await eventually(lambda: _is(process, [('api', 'cancelled', True)]))
