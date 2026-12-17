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
