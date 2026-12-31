from typing import override

import pytest

from app.features.conversations.compaction import CompactionService
from app.features.conversations.rendering import RenderContext
from lib.llm import LLMClient, LLMContract, ModelRef, ProviderConfig, TextChunk
from tests.helpers.logging import make_logger
from tests.unit.app.features.agents.test_agent_runner import FakeLLM
from tests.unit.app.features.conversations.test_rendering import event


class FakeLLMContract(LLMContract):
    def __init__(self, client: LLMClient | None) -> None:
        self.client = client

    @override
    def client_for(self, ref: ModelRef) -> LLMClient | None:
        return self.client

    @override
    def provider_for(self, ref: ModelRef) -> ProviderConfig | None:
        return None


@pytest.mark.parametrize('raw', ['not JSON', '{"summary":123}', '{"summary":""}'])
async def test_an_invalid_summary_creates_no_draft_and_is_not_retried(raw: str) -> None:
    client = FakeLLM([[TextChunk(text=raw)], [TextChunk(text=raw)]])
    service = CompactionService(FakeLLMContract(client), logger=make_logger())
    assert (
        await service.summarize(
            (event(1),),
            RenderContext(),
            ModelRef(model='test'),
            force=True,
        )
        is None
    )
    assert len(client.requests) == 1


async def test_valid_summary_after_retry_preserves_facts_and_open_items() -> None:
    client = FakeLLM(
        [
            [TextChunk(text='bad')],
            [
                TextChunk(
                    text='{"summary":"recap","key_facts":["fact"],"open_items":["todo"]}',
                ),
            ],
        ],
    )
    result = await CompactionService(
        FakeLLMContract(client),
        max_retries=1,
        logger=make_logger(),
    ).summarize((event(1),), RenderContext(), ModelRef(model='test'), force=True)
    assert result is not None
    assert result.payload['key_facts'] == ['fact']
    assert result.payload['open_items'] == ['todo']
    assert result.folded[0].seq == 1


async def test_missing_model_or_no_events_never_calls_the_llm() -> None:
    service = CompactionService(FakeLLMContract(None), logger=make_logger())
    assert (
        await service.summarize(
            (event(1),),
            RenderContext(),
            ModelRef(model='missing'),
            force=True,
        )
        is None
    )
    assert (
        await service.summarize(
            (),
            RenderContext(),
            ModelRef(model='missing'),
            force=True,
        )
        is None
    )


async def test_manual_compaction_ignores_threshold_and_keeps_custom_instruction_and_cache_prefix() -> (
    None
):
    from lib.llm import TextSegment

    client = FakeLLM([[TextChunk(text='{"summary":"recap"}')]])
    service = CompactionService(
        FakeLLMContract(client),
        instructions='agent rules',
        instruction='custom summary',
        logger=make_logger(),
    )
    draft = await service.summarize(
        (event(1), event(2)),
        RenderContext(),
        ModelRef(model='test'),
        force=True,
    )
    assert draft is not None
    assert [item.seq for item in draft.folded] == [1, 2]
    request = client.requests[0]
    assert request.messages[0].cacheable
    assert request.messages[-2].cacheable
    assert request.messages[0].segments == (TextSegment(text='agent rules'),)
    instruction = request.messages[-1].segments[0]
    assert isinstance(instruction, TextSegment)
    assert instruction.text.startswith('custom summary')
    assert request.output_schema is not None
