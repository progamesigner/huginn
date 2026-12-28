from .types import ModelCapabilities

_CATALOG = (
    (('claude-',), ModelCapabilities(vision=True, documents=True, cache=True)),
    (
        ('gpt-4o', 'gpt-4.1', 'gpt-5', 'o3', 'o4', 'gemini-'),
        ModelCapabilities(vision=True, documents=True),
    ),
)


def model_capabilities(model: str) -> ModelCapabilities | None:
    name = model.split('/', 1)[-1]
    for prefixes, capabilities in _CATALOG:
        if name.startswith(prefixes):
            return capabilities
    return None


GEMINI_THINKING_BUDGETS = {'low': 1024, 'medium': 8192, 'high': 24576}


def uses_thinking_budget(model: str) -> bool:
    return model.removeprefix('models/').startswith('gemini-2.5')


def supported_efforts(adapter: str, model: str) -> tuple[str, ...]:
    if adapter == 'anthropic':
        return ('low', 'medium', 'high', 'xhigh', 'max')
    if adapter == 'gemini':
        if uses_thinking_budget(model):
            return tuple(GEMINI_THINKING_BUDGETS)
        return ('minimal', 'low', 'medium', 'high', 'xhigh')
    return ('none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max')
