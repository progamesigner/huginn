from collections.abc import AsyncGenerator

from lib.llm import (
    CompletionChunk,
    CompletionRequest,
    FinishChunk,
    LLMClient,
    TextChunk,
    ThinkingChunk,
    ToolCallChunk,
)

from .contracts import SharedBudget
from .exceptions import BudgetSpentError


def estimate_tokens(*texts: str) -> int:
    # NOTE: three bytes a token errs high for prose and JSON in most languages
    return sum(len(text.encode()) for text in texts) // 3 + 1


def _written(chunk: CompletionChunk) -> str:
    match chunk:
        case TextChunk(text=text) | ThinkingChunk(text=text):
            return text
        case ToolCallChunk(name=name, arguments=arguments):
            return (name or '') + arguments
        case FinishChunk():
            return ''


async def metered(
    client: LLMClient,
    request: CompletionRequest,
    budget: SharedBudget,
) -> AsyncGenerator[CompletionChunk]:
    """Stream one request whose cost is held first and settled when it ends.

    Close it with `aclosing`, so a consumer that stops early settles at once.
    """
    prompt = estimate_tokens(str(request.messages), str(request.tools))
    wanted = request.max_completion_tokens or budget.completion_tokens
    output = await budget.reserve(prompt, wanted)
    if output is None:
        raise BudgetSpentError('the shared budget is spent')
    written = 0
    tokens = None
    try:
        async for chunk in client.stream(
            request.model_copy(
                update={'max_completion_tokens': output, 'retry': False},
            ),
        ):
            written += len(_written(chunk).encode())
            if isinstance(chunk, FinishChunk):
                tokens = chunk.tokens
                if chunk.reason == 'length' and output < wanted:
                    budget.exhausted = True
            yield chunk
    finally:
        # NOTE: a request that failed midway may be billed, so it is charged by estimate
        budget.settle(prompt + output, tokens or prompt + written // 3)
