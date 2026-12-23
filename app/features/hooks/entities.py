from typing import Annotated, Literal

from pydantic import Field, JsonValue

from app.core.schema import AppValue
from app.features.agents.config import BindingSource

from .config import HookConfig, HookEvent, OnError

# NOTE: a document hook is less trusted, so it gets less time and a shorter cache
DOCUMENT_TIMEOUT = 5
DOCUMENT_TTL = 300


class DocumentRef(AppValue):
    ref: str


class _DocumentHook(AppValue):
    event: HookEvent = 'turn'
    tools: tuple[str, ...] = ('*',)
    on_error: OnError = 'block'
    bind: Annotated[dict[str, BindingSource], Field()] = Field(default_factory=dict)
    cache_ttl: Annotated[int, Field(gt=0, le=DOCUMENT_TTL)] = DOCUMENT_TTL
    timeout: Annotated[int, Field(gt=0, le=DOCUMENT_TIMEOUT)] = DOCUMENT_TIMEOUT


class DocumentMCPHook(_DocumentHook):
    kind: Literal['mcp']
    server: str
    tool: str
    arguments: Annotated[dict[str, JsonValue], Field()] = Field(default_factory=dict)


class DocumentHTTPHook(_DocumentHook):
    # NOTE: GET only, with no headers
    kind: Literal['http']
    url: str


type DocumentHook = DocumentMCPHook | DocumentHTTPHook


class EffectiveHook(AppValue):
    name: str
    hook: HookConfig | DocumentHook

    @property
    def from_document(self) -> bool:
        return isinstance(self.hook, _DocumentHook)


class MergedHooks(AppValue):
    hooks: tuple[EffectiveHook, ...]
    rejected: tuple[str, ...] = ()
    # NOTE: what was left out and might have blocked a call, as the reason names it
    unloaded: tuple[str, ...] = ()
