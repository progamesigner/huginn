from collections.abc import Callable

import httpx2
import pytest
from pydantic import SecretStr

from lib.http import HTTPClientManager
from lib.llm import (
    Adapter,
    CompletionRequest,
    LLMClient,
    Message,
    ProviderConfig,
    TextSegment,
)
from lib.llm.adapters.anthropic import AnthropicAdapter
from lib.llm.adapters.gemini import GeminiAdapter
from lib.llm.adapters.openai import OpenAIAdapter


class Unavailable:
    """Answers every attempt with a 503 that SDKs treat as worth repeating."""

    def __init__(self) -> None:
        self.attempts = 0

    def answer(self, request: httpx2.Request) -> httpx2.Response:
        self.attempts += 1
        return httpx2.Response(
            503,
            headers={'retry-after-ms': '1'},
            json={'error': {'message': 'busy', 'code': 503, 'status': 'UNAVAILABLE'}},
        )


@pytest.mark.parametrize(
    ('adapter', 'build', 'ordinary'),
    [
        ('openai', OpenAIAdapter, 3),
        ('anthropic', AnthropicAdapter, 3),
        ('gemini', GeminiAdapter, 1),
    ],
)
async def test_a_request_can_turn_off_hidden_retries(
    adapter: Adapter,
    build: Callable[[ProviderConfig, HTTPClientManager], LLMClient],
    ordinary: int,
) -> None:
    provider = ProviderConfig(
        name='upstream',
        adapter=adapter,
        api_key=SecretStr('secret'),
        base_url='https://api.example',
    )
    for retry, attempts in ((True, ordinary), (False, 1)):
        upstream = Unavailable()
        request = CompletionRequest(
            model='model',
            messages=(Message(role='user', segments=(TextSegment(text='hi'),)),),
            retry=retry,
        )
        http = HTTPClientManager(transport=httpx2.MockTransport(upstream.answer))
        with pytest.raises(Exception, match=r'busy|503'):
            async for _ in build(provider, http).stream(request):
                pass
        assert upstream.attempts == attempts
