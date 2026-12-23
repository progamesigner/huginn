"""Merge an agent's own hooks document under huginn.yaml."""

import json
from collections.abc import Mapping, Sequence
from urllib.parse import urlsplit

from pydantic import JsonValue, ValidationError

from app.features.agents.config import MCPRef

from .config import DocumentHooksConfig, HookConfig
from .entities import (
    DocumentHook,
    DocumentHTTPHook,
    DocumentMCPHook,
    DocumentRef,
    EffectiveHook,
    MergedHooks,
)

# NOTE: the argument that carries the event, which a document may not set
EVENT_ARGUMENT = 'hook_event'


def merge(
    hooks: Mapping[str, HookConfig],
    attached: Sequence[str],
    allowed: DocumentHooksConfig,
    servers: Mapping[str, MCPRef],
    documents: Sequence[JsonValue],
) -> MergedHooks:
    """The union of an agent's yaml hooks and its documents; huginn.yaml wins.

    `servers` are the agent's own MCP references. Nothing is expanded from the
    environment, and an entry that breaks a rule is left out and named.
    """
    effective = {name: EffectiveHook(name=name, hook=hooks[name]) for name in attached}
    rejected = list[str]()
    unloaded = list[str]()
    for document in documents:
        if not isinstance(document, dict):
            rejected.append('(document)')
            unloaded.append('the hooks document')
            continue
        for name, entry in document.items():
            if isinstance(entry, dict) and 'ref' in entry:
                target = _reference(hooks, entry)
                if target is None:
                    rejected.append(name)
                    if _may_block(hooks, entry):
                        unloaded.append(f'hook {name!r}')
                else:
                    effective[target] = EffectiveHook(name=target, hook=hooks[target])
                continue
            hook = _parse(entry)
            if name in hooks or hook is None or not _permitted(hook, allowed, servers):
                rejected.append(name)
                # NOTE: a yaml hook of that name takes its place when attached
                if name not in effective and _may_block(hooks, entry):
                    unloaded.append(f'hook {name!r}')
                continue
            # NOTE: a second document's hook of the same name runs as well
            key = name
            while key in effective and effective[key].hook != hook:
                key += "'"
            effective[key] = EffectiveHook(name=key, hook=hook)
    return MergedHooks(
        hooks=tuple(effective.values()),
        rejected=tuple(rejected),
        unloaded=tuple(unloaded),
    )


def _may_block(hooks: Mapping[str, HookConfig], entry: JsonValue) -> bool:
    """Whether a left-out entry could have stopped a call; unclear means it could."""
    if not isinstance(entry, dict):
        return True
    if 'ref' in entry:
        name = entry['ref']
        hook = hooks.get(name) if isinstance(name, str) else None
        return hook is None or (
            hook.event == 'before_tool' and hook.on_error == 'block'
        )
    return (
        entry.get('event', 'turn') not in ('turn', 'after_tool', 'after_reply')
        and entry.get('on_error') != 'continue'
    )


def _reference(hooks: Mapping[str, HookConfig], entry: JsonValue) -> str | None:
    try:
        name = DocumentRef.model_validate(entry).ref
    except ValidationError:
        return None
    hook = hooks.get(name)
    return name if hook is not None and hook.document_callable else None


def _parse(entry: JsonValue) -> DocumentHook | None:
    if not isinstance(entry, dict):
        return None
    model = DocumentMCPHook if entry.get('kind') == 'mcp' else DocumentHTTPHook
    try:
        return model.model_validate_json(json.dumps(entry))
    except ValueError:
        return None


def _permitted(
    hook: DocumentHook,
    allowed: DocumentHooksConfig,
    servers: Mapping[str, MCPRef],
) -> bool:
    if any(
        source not in allowed.bindable or source.startswith(('vars.', 'binding.'))
        for source in hook.bind.values()
    ):
        return False
    if isinstance(hook, DocumentHTTPHook):
        return _listed(hook.url, allowed.http_hosts)
    ref = servers.get(hook.server)
    if ref is None or hook.tool not in ref.allow:
        return False
    if hook.tool not in allowed.mcp_tools.get(hook.server, ()):
        return False
    supplied = {*ref.inject, *ref.bind, EVENT_ARGUMENT}
    return supplied.isdisjoint({*hook.arguments, *hook.bind})


def _listed(url: str, hosts: Sequence[str]) -> bool:
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    if parts.scheme != 'https' or parts.username or parts.password:
        return False
    host = parts.hostname or ''
    # NOTE: a listed host means its HTTPS port; another port is listed as host:port
    return (host if port in (None, 443) else f'{host}:{port}') in hosts
