import json
from collections.abc import Mapping
from typing import Annotated, Literal
from urllib.parse import urlsplit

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


def parse_hook(entry: JsonValue) -> DocumentHook | None:
    if not isinstance(entry, dict):
        return None
    model = DocumentMCPHook if entry.get('kind') == 'mcp' else DocumentHTTPHook
    try:
        return model.model_validate_json(json.dumps(entry))
    except ValueError:
        return None


def cleaned_hooks(value: Mapping[str, JsonValue]) -> dict[str, JsonValue] | None:
    """The document, or None when any entry is malformed or could hold a secret.

    One bad entry fails the whole document, because dropping it could drop a block.
    """
    return dict(value) if all(_well_formed(v) for v in value.values()) else None


def _well_formed(entry: JsonValue) -> bool:
    if isinstance(entry, dict) and 'ref' in entry:
        return entry.keys() == {'ref'} and isinstance(entry['ref'], str)
    match parse_hook(entry):
        case None:
            return False
        case DocumentHTTPHook(url=url):
            try:
                parts = urlsplit(url)
            except ValueError:
                return False
            return not (
                parts.username or parts.password or parts.query or parts.fragment
            )
        case _:
            return True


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
