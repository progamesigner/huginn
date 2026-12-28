import pytest

from lib.llm import CompletionRequest, Effort
from lib.llm.adapters.gemini import build_config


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
