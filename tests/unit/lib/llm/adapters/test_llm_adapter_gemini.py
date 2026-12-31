import json

import httpx2
import pytest
from pydantic import JsonValue, SecretStr

from lib.http import HTTPClientManager
from lib.llm import (
    CompletionRequest,
    Effort,
    FinishChunk,
    Message,
    ProviderConfig,
    TextSegment,
)
from lib.llm.adapters.gemini import GeminiAdapter, build_config


def test_gemini_leaves_thinking_to_the_api_by_default() -> None:
    request = CompletionRequest(model='gemini-3-flash', messages=())
    assert build_config(request).thinking_config is None


@pytest.mark.parametrize(
    ('level', 'budget'),
    [('low', 1024), ('medium', 8192), ('high', 24576)],
)
def test_gemini_effort_depends_on_model(level: Effort, budget: int) -> None:
    request = CompletionRequest(model='gemini-3-flash', messages=(), effort=level)
    thinking = build_config(request).thinking_config
    assert thinking is not None
    assert thinking.thinking_level == level.upper()
    older = request.model_copy(update={'model': 'models/gemini-2.5-pro'})
    thinking = build_config(older).thinking_config
    assert thinking is not None
    assert thinking.thinking_budget == budget


@pytest.mark.parametrize('level', ['minimal', 'xhigh'])
def test_gemini_forwards_extended_levels(level: Effort) -> None:
    request = CompletionRequest(model='gemini-helium', messages=(), effort=level)
    thinking = build_config(request).thinking_config
    assert thinking is not None
    assert thinking.thinking_level == level.upper()


@pytest.mark.parametrize(
    'body',
    [
        {'candidates': [{'finishReason': 'SAFETY'}]},
        {'promptFeedback': {'blockReason': 'SAFETY'}},
    ],
)
async def test_gemini_reports_a_filtered_answer_as_a_refusal(
    body: dict[str, JsonValue],
) -> None:
    transport = httpx2.MockTransport(
        lambda _: httpx2.Response(
            200,
            headers={'content-type': 'text/event-stream'},
            text=f'data: {json.dumps(body)}\n\n',
        ),
    )
    adapter = GeminiAdapter(
        ProviderConfig(name='gemini', adapter='gemini', api_key=SecretStr('key')),
        HTTPClientManager(transport=transport),
    )
    message = Message(role='user', segments=(TextSegment(text='hi'),))
    request = CompletionRequest(model='gemini-3-flash', messages=(message,))

    chunks = [chunk async for chunk in adapter.stream(request)]

    assert chunks == [FinishChunk(reason='refusal')]
