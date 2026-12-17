import asyncio
from collections.abc import Sequence
from typing import override

import pytest

from app.contracts.channels import ReplyArtifact
from app.features.agents.contracts import ToolOutput, TypedTool
from app.features.agents.entities import TranscriptExecution
from app.features.agents.exceptions import ToolRecordingError
from app.features.agents.services import AgentRunner
from app.features.agents.tooling import ToolSet
from lib.llm import (
    FinishChunk,
    TextChunk,
    ToolCallChunk,
    ToolCallSegment,
    ToolResultSegment,
)
from tests.helpers.clock import FakeClock
from tests.helpers.logging import make_logger
from tests.helpers.replies import RecordingReply
from tests.unit.app.features.agents.test_agent_runner import (
    FakeLLM,
    ProbeParams,
    make_turn,
)


class ControlledTool(TypedTool[ProbeParams]):
    name = 'controlled'
    description = 'wait for permission to finish'
    params = ProbeParams

    def __init__(self, release: asyncio.Event, done: asyncio.Event) -> None:
        self.release, self.done = release, done

    @override
    async def run(self, params: ProbeParams) -> ToolOutput:
        await self.release.wait()
        self.done.set()
        return 'completed side effect'


async def test_cancel_records_later_completed_call_before_unfinished_earlier_call() -> (
    None
):
    release, done = asyncio.Event(), asyncio.Event()
    immediate = asyncio.Event()
    immediate.set()
    tools = ToolSet(
        {
            'first': ControlledTool(release, asyncio.Event()),
            'later': ControlledTool(immediate, done),
        },
        logger=make_logger(),
    )
    batches = list[tuple[ToolResultSegment, ...] | None]()

    async def record(
        calls: tuple[ToolCallSegment, ...],
        results: tuple[ToolResultSegment, ...] | None,
        artifacts: Sequence[Sequence[ReplyArtifact]],
    ) -> None:
        assert [call.id for call in calls] == ['a', 'b']
        batches.append(results)

    llm = FakeLLM(
        [
            [
                ToolCallChunk(index=0, id='a', name='first', arguments='{}'),
                ToolCallChunk(index=1, id='b', name='later', arguments='{}'),
                FinishChunk(reason='tool_calls'),
            ],
        ],
    )
    runner = AgentRunner(llm, tools, FakeClock(), logger=make_logger(), recorder=record)
    task = asyncio.create_task(runner.run(make_turn(), RecordingReply()))
    await asyncio.wait_for(done.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert batches[0] is None
    results = batches[1]
    assert results is not None
    assert [
        (result.tool_call_id, result.content, result.error) for result in results
    ] == [('a', 'cancelled', True), ('b', 'completed side effect', False)]


@pytest.mark.parametrize('fail_result', [False, True])
async def test_recorder_timeout_escapes_turn_timeout_conversion(
    fail_result: bool,
) -> None:
    async def record(
        calls: tuple[ToolCallSegment, ...],
        results: tuple[ToolResultSegment, ...] | None,
        artifacts: Sequence[Sequence[ReplyArtifact]],
    ) -> None:
        if (results is not None) == fail_result:
            raise TimeoutError('database audit unavailable')

    llm = FakeLLM(
        [
            [
                ToolCallChunk(index=0, id='a', name='missing', arguments='{}'),
                FinishChunk(reason='tool_calls'),
            ],
        ],
    )
    runner = AgentRunner(
        llm,
        ToolSet(logger=make_logger()),
        FakeClock(),
        logger=make_logger(),
        recorder=record,
    )
    with pytest.raises(ToolRecordingError):
        await runner.run(make_turn(), RecordingReply())


async def test_recorder_failure_fails_run_and_salvages_streamed_text() -> None:
    from tests.unit.app.features.agents.test_turn_handler import (
        FakeLocalRuns,
        FakeStore,
        request,
        tracked_handler,
    )

    class BrokenAudit(FakeStore):
        @override
        async def tool_events(
            self,
            execution: TranscriptExecution,
            agent: str,
            calls: tuple[ToolCallSegment, ...],
            results: tuple[ToolResultSegment, ...] | None,
            artifacts: Sequence[Sequence[ReplyArtifact]],
        ) -> None:
            raise TimeoutError('audit unavailable')

    llm = FakeLLM(
        [
            [
                TextChunk(text='partial answer'),
                ToolCallChunk(index=0, id='a', name='missing', arguments='{}'),
                FinishChunk(reason='tool_calls'),
            ],
        ],
    )
    runs, store, reply = FakeLocalRuns(), BrokenAudit(), RecordingReply()
    handler = tracked_handler(llm, runs)
    handler.store = store
    with pytest.raises(ToolRecordingError):
        await handler.handle(request('hello'), reply)
    assert runs.ended == [('failed', 'Could not persist tool events')]
    assert store.transcript.recorded == [(('hello',), 'partial answer')]
    assert 'timeout' not in reply.endings
