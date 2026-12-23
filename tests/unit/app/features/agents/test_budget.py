import asyncio
import random
from collections.abc import AsyncIterator

import pytest

from app.contracts.workflows import WorkflowBudget
from app.features.agents.budget import metered
from app.features.agents.contracts import SharedBudget
from app.features.agents.exceptions import BudgetSpentError
from lib.llm import (
    CompletionChunk,
    CompletionRequest,
    FinishChunk,
    Message,
    TextChunk,
    TextSegment,
    ToolCallChunk,
)


def budget(tokens: int = 1000, calls: int = 100, output: int = 200) -> SharedBudget:
    return SharedBudget(
        WorkflowBudget(
            llm_calls=calls,
            tool_calls=10,
            tokens=tokens,
            completion_tokens=output,
        ),
    )


async def test_a_request_holds_its_input_and_largest_output() -> None:
    shared = budget()
    assert await shared.reserve(100, 500) == 500
    # No limit of its own: the configured ceiling, and never more than is left.
    assert await shared.reserve(100, None) == 200
    shared.settle(600, 50)
    shared.settle(300, 50)
    assert shared.remaining().tokens == 900
    assert await shared.reserve(100, 5000) == 800


async def test_a_request_that_does_not_fit_waits_for_the_others() -> None:
    shared = budget()
    assert await shared.reserve(400, 400) == 400
    waiting = asyncio.create_task(shared.reserve(400, 400))
    await asyncio.sleep(0)
    assert not waiting.done()
    shared.settle(800, 100)
    assert await waiting == 400
    assert not shared.exhausted


async def test_a_waiting_request_fails_once_nothing_can_free_enough() -> None:
    shared = budget()
    assert await shared.reserve(400, 400) == 400
    waiting = [asyncio.create_task(shared.reserve(400, 400)) for _ in range(3)]
    await asyncio.sleep(0)
    shared.settle(800, 990)
    assert await asyncio.gather(*waiting) == [None, None, None]
    assert shared.exhausted


async def test_a_balance_of_zero_is_spent_at_once() -> None:
    shared = budget()
    assert await shared.reserve(500, 500) == 500
    assert not shared.exhausted
    shared.settle(1000, 1000)
    assert shared.exhausted
    assert not shared.take_tool_calls(1)


async def test_parallel_requests_never_spend_more_than_the_budget() -> None:
    async def spend(rng: random.Random, shared: SharedBudget) -> int:
        spent = 0
        for _ in range(rng.randrange(1, 6)):
            prompt = rng.randrange(1, 400)
            output = await shared.reserve(prompt, rng.choice([None, 1, 50, 900]))
            if output is None:
                break
            await asyncio.sleep(0)
            used = rng.randrange(1, prompt + output + 1)
            spent += used
            shared.settle(prompt + output, used)
        return spent

    for seed in range(200):
        rng = random.Random(seed)
        total = rng.randrange(1, 3000)
        shared = budget(total, calls=rng.randrange(1, 30))
        # The timeout is what a deadlock would run into.
        async with asyncio.timeout(5):
            spent = sum(await asyncio.gather(*(spend(rng, shared) for _ in range(6))))
        assert spent <= total, seed
        assert shared.remaining().tokens == total - spent


class Client:
    def __init__(
        self,
        *chunks: CompletionChunk,
        error: Exception | None = None,
    ) -> None:
        self.chunks = chunks
        self.error = error
        self.requests = list[CompletionRequest]()

    async def stream(
        self,
        request: CompletionRequest,
    ) -> AsyncIterator[CompletionChunk]:
        self.requests.append(request)
        for chunk in self.chunks:
            yield chunk
        if self.error is not None:
            raise self.error


REQUEST = CompletionRequest(
    model='m',
    messages=(Message(role='user', segments=(TextSegment(text='hello'),)),),
)


async def test_reported_usage_replaces_the_reservation() -> None:
    shared = budget()
    client = Client(TextChunk(text='hi'), FinishChunk(reason='stop', tokens=40))
    assert len([chunk async for chunk in metered(client, REQUEST, shared)]) == 2
    assert shared.remaining().tokens == 960
    assert shared.remaining().llm_calls == 99
    assert client.requests[0].max_completion_tokens == 200
    assert not client.requests[0].retry


@pytest.mark.parametrize('error', [None, RuntimeError('dropped')])
async def test_an_estimate_counts_everything_the_model_wrote(
    error: Exception | None,
) -> None:
    left = list[int]()
    for chunk in (
        TextChunk(text=''),
        TextChunk(text='x' * 900),
        ToolCallChunk(index=0, id='c', name='t', arguments='x' * 900),
    ):
        shared = budget()
        try:
            async for _ in metered(Client(chunk, error=error), REQUEST, shared):
                pass
        except RuntimeError:
            assert error is not None
        left.append(shared.remaining().tokens)
    assert left[0] < 1000
    assert left[0] - left[1] >= 300
    assert left[0] - left[2] >= 300


async def test_an_output_cut_short_by_the_budget_means_it_is_spent() -> None:
    shared = budget(200)
    client = Client(FinishChunk(reason='length', tokens=150))
    async for _ in metered(client, REQUEST, shared):
        pass
    limit = client.requests[0].max_completion_tokens
    assert limit is not None
    assert limit < 200
    assert shared.exhausted


async def test_nothing_is_sent_once_the_budget_is_spent() -> None:
    client = Client()
    with pytest.raises(BudgetSpentError):
        async for _ in metered(client, REQUEST, budget(calls=0)):
            pass
    assert not client.requests
