import copy
import json
import re
from collections.abc import Iterator
from typing import cast

from pydantic import BaseModel, JsonValue, SecretStr, TypeAdapter, ValidationError

from app.contracts.runs import EXECUTOR_PATTERN
from lib.llm.catalog import model_capabilities

from .equivalence import same_value
from .exceptions import ConfigError, InvalidConfigError
from .loader import (
    _normalize_executors,
    _normalize_media,
    _normalize_use,
    _normalize_v2,
)
from .registry import SectionRegistry
from .types import DurationSeconds

type Document = dict[str, JsonValue]


def _expand_fields(section: str, models: dict[str, str]) -> tuple[str, ...]:
    return (
        section,
        *(
            f'{section}.{model}.{field}'
            for model, fields in models.items()
            for field in fields.split()
        ),
    )


_REDACTED_POLICY = 'projected: Secret references compare as text; literal secrets are redacted in reports.'
_COVERAGE_GROUPS = (
    (
        'excluded: Runtime MCP is opt-in and has no v0.13 definitions to migrate.',
        _expand_fields(
            'dynamic_mcp',
            {
                'DynamicMCPPolicy': (
                    'hosts credentials max_connections max_scopes max_servers_per_scope '
                    'idle_timeout connect_timeout discovery_timeout call_timeout cooldown '
                    'close_timeout shutdown_timeout max_document_entries'
                ),
                'HostPolicy': (
                    'ports allow_http allow_private allow max_tools max_description '
                    'max_schema_bytes max_schema_depth max_result_bytes max_tools_response_bytes'
                ),
                'MCPCredential': 'agents origin path_prefix header value',
            },
        ),
    ),
    (
        'projected: Effective agent execution, instructions, tools, MCP and delegation settings.',
        _expand_fields(
            'agents',
            {
                'AgentConfig': (
                    'assets brief claim_timeout commands description effort hooks instructions '
                    'instructions_file max_completion_tokens max_iterations mcp skills '
                    'subagents tool_timeout tools turn_timeout'
                ),
                'BriefConfig': 'source writable writers',
                'ExecutorSelection': 'executor model',
                'MCPRef': 'allow bind delegate inject',
                'SkillsConfig': 'allow source',
                'SubagentDefinitionConfig': (
                    'description instructions max_completion_tokens max_iterations '
                    'model tools turn_timeout'
                ),
                'SubagentsConfig': 'allow definitions max_concurrency source',
                'ToolRef': 'bind inject name params',
            },
        ),
    ),
    (
        'projected: Credential references, message targets, agent/tool/run access and routing.',
        _expand_fields(
            'api_keys',
            {
                'ApiKeyConfig': 'agent agents messages models router runs tools',
                'ApiKeyMessagesConfig': 'channel chat group_members',
                'ApiKeyRunsConfig': 'executors',
                'ApiKeyToolsConfig': 'deny',
                'ExecutorSelection': 'executor model',
                'RouterConfig': 'engine fallback history_turns min_confidence min_margin model shadow',
                'RouterShadowConfig': 'model',
            },
        ),
    ),
    (
        'projected: Effective named sources, source settings and asset inventory limit.',
        _expand_fields(
            'assets',
            {
                'AssetGlobs': 'command skill subagent workflow',
                'AssetsConfig': (
                    'max_description max_descriptions max_entries max_file_bytes'
                    ' max_files sources'
                ),
                'DocumentPaths': 'hooks mcp permissions',
                'FilesystemAssetGlobs': 'command skill subagent workflow',
                'FilesystemAssetSourceConfig': (
                    'brief_path command_agent_field documents globs kind root'
                    ' shared_documents'
                ),
                'FilesystemDocumentPaths': 'hooks mcp permissions',
                'MCPAssetSourceConfig': (
                    'bind brief_path command_agent_field documents globs inject kind'
                    ' list_tool read_only_tools read_tool'
                    ' scope_key server shared_documents write_arguments write_tool'
                ),
                'WriteArguments': 'content expected_absent expected_version path',
            },
        ),
    ),
    (
        'projected: Canonical blob retention settings.',
        _expand_fields(
            'blobs',
            {'BlobsConfig': 'retention', 'RetentionConfig': 'generated inbound'},
        ),
    ),
    (
        'projected: Canonical channel transport, access and effective routing policy.',
        _expand_fields(
            'channels',
            {
                'RouterConfig': 'engine fallback history_turns min_confidence min_margin model shadow',
                'RouterShadowConfig': 'model',
                'TelegramChannelConfig': 'agent agents kind router webhook_base_url',
            },
        ),
    ),
    (
        'projected: Canonical compaction summary instructions.',
        _expand_fields('compaction', {'CompactionConfig': 'summary_prompt'}),
    ),
    (
        'projected: Effective budgets, model selection and routing defaults.',
        _expand_fields(
            'defaults',
            {
                'DefaultsConfig': (
                    'max_completion_tokens max_iterations router_instructions '
                    'router_prompt turn_timeout'
                ),
            },
        ),
    ),
    (
        'projected: Canonical hook definitions, arguments, bindings and cache policy.',
        _expand_fields(
            'hooks',
            {
                'HTTPHookConfig': 'bind cache_ttl document_callable event kind method on_error timeout tools url',
                'MCPHookConfig': 'arguments bind cache_ttl document_callable event kind on_error server timeout tool tools',
                'ShellHookConfig': 'bind cache_ttl command document_callable event inherit_env kind on_error timeout tools',
            },
        ),
    ),
    (
        'excluded: Added after v0.13; a converted file has no rules, which allows every call.',
        (
            'permissions',
            *_expand_fields(
                'permissions',
                {'PermissionRule': 'action tool', 'PermissionsConfig': 'rules safe'},
            ),
        ),
    ),
    (
        'excluded: Added after v0.13; a converted file names no library of documents.',
        ('agents.AgentConfig.documents', 'agents.DocumentsConfig.source'),
    ),
    (
        'excluded: Added after v0.13; a converted file lets no document reach anything.',
        (
            'document_hooks',
            *_expand_fields(
                'document_hooks',
                {'DocumentHooksConfig': 'bindable event_content http_hosts mcp_tools'},
            ),
        ),
    ),
    (
        'projected: Canonical global execution and scheduling limits.',
        _expand_fields(
            'limits',
            {
                'LimitsConfig': (
                    'callback_max_ttl default_trigger_rate_per_min max_run_depth '
                    'schedule_max_per_conversation schedule_min_interval'
                ),
            },
        ),
    ),
    (
        'projected: MCP connections and effective per-consumer permissions and bindings.',
        _expand_fields(
            'mcp_servers',
            {'MCPServerConfig': 'allow bind delegate inject transport url'},
        ),
    ),
    (
        'projected: Resolved ordered answer chains, including referenced profile entries.',
        _expand_fields('profiles', {'ExecutorSelection': 'executor model'}),
    ),
    (
        'projected: Provider connections, model availability and declared and referenced capabilities.',
        _expand_fields(
            'providers',
            {
                'DecisionProviderConfig': 'adapter models timeout type url',
                'ProviderConfig': 'adapter base_url models',
            },
        ),
    ),
    (
        'projected: Effective capability for every declared and referenced chat model.',
        tuple(
            f'providers.CapabilityOverrides.{f}'
            for f in ('cache', 'documents', 'vision')
        ),
    ),
    (
        'projected: Effective legacy skill sources, globs and inherited MCP bindings.',
        _expand_fields(
            'skills',
            {
                'FilesystemSkillSourceConfig': 'glob kind root',
                'MCPSkillSourceConfig': 'bind glob inject kind list_tool read_tool server',
                'SkillsConfig': 'source sources',
            },
        ),
    ),
    (
        'projected: Referenced tool configuration, overlays, executor permissions and media.',
        _expand_fields(
            'tools',
            {
                'AskUserToolConfig': 'description kind',
                'BrowserToolConfig': 'description idle kind max_chars timeout',
                'CallbackToolConfig': 'base_url description kind max_ttl_s max_uses',
                'DocumentToolConfig': 'description kind max_chars',
                'ExecutorSelection': 'executor model',
                'FetchToolConfig': 'description kind max_bytes max_chars timeout',
                'ImageToolConfig': 'base_url description kind max_bytes model quality size vendor',
                'PresentOptionsToolConfig': 'description kind',
                'ProposeActionToolConfig': 'description kind',
                'ReactToolConfig': 'description kind',
                'ReplySegmentToolConfig': 'description kind',
                'RunsToolConfig': 'description executors kind max_attempts max_chars notify timeout_s',
                'SchedulesToolConfig': 'description executors kind max_attempts timeout_s',
                'SpeechToolConfig': 'base_url description format kind max_chars model transport vendor voice',
                'TasksToolConfig': 'description kind',
                'WebSearchToolConfig': 'base_url description kind timeout',
                'WritingToolConfig': 'description kind max_bytes',
            },
        ),
    ),
    (
        'projected: Resolved transcription connection, mode and language hints.',
        _expand_fields(
            'transcription',
            {'TranscriptionConfig': 'base_url kind language_codes mode model'},
        ),
    ),
    (
        'projected: Canonical trigger credentials, targets, filtering and delivery policy.',
        _expand_fields(
            'triggers',
            {
                'GenericTriggerConfig': 'agent as_handle channel chat kind rate_limit_per_min session',
                'GitHubTriggerConfig': 'agent as_handle channel chat events kind rate_limit_per_min repository session',
            },
        ),
    ),
    (
        'excluded: v0.13 had no decision triggers to migrate.',
        _expand_fields(
            'triggers',
            {'DecisionTriggerConfig': 'choices instructions kind model token'},
        )[1:],
    ),
    (
        'excluded: Earlier versions grant no discussion capabilities.',
        _expand_fields(
            'agents',
            {'AgentConfig': 'group', 'GroupCapabilities': 'tools mcp runner'},
        )[1:],
    ),
    (
        'excluded: Versions before group discussions have no discussion limits.',
        _expand_fields(
            'defaults',
            {
                'DefaultsConfig': 'discussion',
                'DiscussionLimits': 'autonomous min_agents max_agents min_rounds max_rounds',
            },
        )[1:],
    ),
    (
        'excluded: Converted files keep each Telegram group separate by default.',
        _expand_fields(
            'channels',
            {
                'TelegramChannelConfig': (
                    'bot_username shared_groups group_owner group_users '
                    'discussion_groups discussion_rounds'
                ),
            },
        ),
    ),
    (
        'excluded: Added after v0.13; a converted file sends no digest.',
        _expand_fields('tasks', {'TasksConfig': 'digest'}),
    ),
    (
        'excluded: Added after v0.13, so no upgraded file has it; off unless agents are listed.',
        _expand_fields(
            'workflows',
            {
                'WorkflowsConfig': (
                    'agents max_completion_tokens max_concurrency max_llm_calls max_output_chars max_steps '
                    'max_tokens max_tool_calls models source timeout'
                ),
            },
        ),
    ),
    (
        _REDACTED_POLICY,
        (
            'api_keys.ApiKeyConfig.token',
            'channels.TelegramChannelConfig.secret_token',
            'channels.TelegramChannelConfig.token',
            'hooks.HTTPHookConfig.headers',
            'mcp_servers.MCPServerConfig.auth',
            'providers.DecisionProviderConfig.api_key',
            'providers.ProviderConfig.api_key',
            'runners.RunnerConfig.token',
            'tools.BrowserToolConfig.endpoint',
            'tools.ImageToolConfig.api_key',
            'tools.SpeechToolConfig.api_key',
            'tools.WebSearchToolConfig.api_key',
            'transcription.TranscriptionConfig.api_key',
            'triggers.GenericTriggerConfig.token',
            'triggers.GitHubTriggerConfig.secret',
        ),
    ),
)

# Reviewed field inventory; the schema coverage test rejects unclassified additions.
FIELD_COVERAGE = {
    **{key: reason for reason, keys in _COVERAGE_GROUPS for key in keys},
    'agents.AgentConfig.use': 'projected: Ordered answer chain and independent per-agent compaction selection.',
    'agents.AgentConfig.vars': 'excluded: Unused variables have no effect; referenced values are projected in bindings.',
    'defaults.DefaultsConfig.locale': 'projected: Default user-visible locale.',
    'defaults.DefaultsConfig.model': 'projected: Default API selection and runner-only compaction selection.',
    'defaults.DefaultsConfig.time_zone': 'projected: Default rendering time zone.',
    'providers.ProviderConfig.type': 'excluded: The only LLM discriminator value is llm; loader enforces its type.',
    'runners': 'projected: Runner identities and credential references.',
    'syntax.includes': 'excluded: Upgrade refuses includes before conversion or output.',
    'syntax.presets': 'excluded: Expanded into effective agents before either projection.',
    'syntax.version': 'excluded: Validated and removed by the frozen v0.13 normalization.',
}


def _mapping(value: JsonValue) -> Document:
    if not isinstance(value, dict):
        raise InvalidConfigError('equivalence: expected a mapping')
    return value


def _section(data: Document, key: str) -> Document:
    return _mapping(data.get(key, {}))


def _references(value: JsonValue) -> JsonValue:
    if isinstance(value, dict):
        if value.keys() == {'value_from'}:
            reference = _mapping(value['value_from'])
            if reference.keys() == {'env'}:
                return '${' + str(reference['env']) + '}'
        return {key: _references(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_references(item) for item in value]
    return value


def _model(data: Document, node: Document, *, decision: bool = False) -> str | None:
    defaults = _section(data, 'defaults') if not decision else {}
    model = node.get('model') or defaults.get('model')
    provider = node.get('provider') or (
        defaults.get('provider') if not node.get('model') else None
    )
    if model is None:
        return None
    if not isinstance(model, str):
        raise InvalidConfigError('equivalence.model: expected a model name')
    providers = _section(data, 'providers')
    if provider is not None:
        return f'{provider}/{model}'
    candidates = [
        name
        for name, value in providers.items()
        if isinstance(value, dict)
        and (value.get('type', value.get('kind')) == 'decision') == decision
        and isinstance(models := value.get('models', []), (list, dict))
        and model in models
    ]
    if len(candidates) == 1:
        return f'{candidates[0]}/{model}'
    if model.partition('/')[0] in providers:
        return model
    raise InvalidConfigError(f'equivalence.model: cannot resolve {model!r}')


_DURATION_ADAPTER = TypeAdapter(DurationSeconds)
_FLOAT_ADAPTER = TypeAdapter(float)


def _duration(value: JsonValue) -> JsonValue:
    return _DURATION_ADAPTER.validate_python(value) if value is not None else None


def _budget(agent: Document, defaults: Document) -> Document:
    return {
        'max_completion_tokens': agent.get('max_completion_tokens')
        or defaults.get('max_completion_tokens'),
        'max_iterations': agent.get('max_iterations')
        or defaults.get('max_iterations')
        or 10,
        'turn_timeout': _duration(
            agent.get('turn_timeout') or defaults.get('turn_timeout') or 300,
        ),
        'tool_timeout': _duration(agent.get('tool_timeout') or 60),
    }


def _aliases(data: Document, rename: bool) -> dict[str, str]:
    result = dict[str, str]()
    for runner, value in _section(data, 'runners').items():
        values = _mapping(value).get('executors', [])
        if isinstance(values, list):
            for executor in values:
                if isinstance(executor, str):
                    result[executor] = (
                        f'{runner}/{executor}/default'
                        if rename and re.fullmatch(EXECUTOR_PATTERN, executor) is None
                        else executor
                    )
    return result


def _executor(value: JsonValue, aliases: dict[str, str]) -> Document:
    if isinstance(value, str):
        return {'executor': aliases.get(value, value), 'model': None}
    entry = _mapping(value)
    if 'executor' in entry:
        name = str(entry['executor'])
        return {'executor': aliases.get(name, name), 'model': entry.get('model')}
    if len(entry) != 1:
        raise InvalidConfigError(
            'equivalence.executors: expected a single executor/model mapping',
        )
    name, model = next(iter(entry.items()))
    return {'executor': aliases.get(name, name), 'model': model}


def _chain(
    data: Document,
    agent: Document,
    legacy: bool,
    aliases: dict[str, str],
) -> list[JsonValue]:
    budget = _budget(agent, _section(data, 'defaults'))
    if not legacy or 'use' in agent:
        use = agent.get('use', [])
        if not isinstance(use, list):
            raise InvalidConfigError('equivalence.use: expected a normalized chain')
        return [
            {'api': entry, 'budget': budget}
            if isinstance(entry, str)
            else {
                **_executor(entry, aliases),
                'claim_timeout': _duration(agent.get('claim_timeout', 45)),
                'budget': budget,
            }
            for entry in use
        ]
    runtime = _mapping(agent.get('runtime', {}))
    if runtime.get('kind') != 'runner':
        model = _model(data, agent)
        return [{'api': model, 'budget': budget}] if model is not None else []
    executors = runtime.get(
        'executors',
        [runtime['executor']] if 'executor' in runtime else [],
    )
    if not isinstance(executors, list):
        raise InvalidConfigError('equivalence.runtime.executors: expected a list')
    chain = list[JsonValue](
        {
            **_executor(entry, aliases),
            'claim_timeout': _duration(runtime.get('claim_timeout', 45)),
            'budget': budget,
        }
        for entry in executors
    )
    fallback = agent.get('fallback')
    if isinstance(fallback, dict):
        selected = dict(agent)
        if fallback.get('kind') == 'api':
            selected.update(
                {key: value for key, value in fallback.items() if value is not None},
            )
        chain.append(
            {
                'api': _model(data, selected),
                'budget': _budget(selected, _section(data, 'defaults')),
            },
        )
    return chain


def _injection(defaults: Document, local: Document) -> Document:
    return {
        field: _section(defaults, field) | _section(local, field)
        for field in ('inject', 'bind')
    }


def _resolve_vars(
    node: Document,
    variables: Document,
    field: str = 'inject',
) -> Document:
    result = copy.deepcopy(node)
    bindings = dict(_section(result, 'bind'))
    values = dict(_section(result, field))
    for key, expression in list(bindings.items()):
        if isinstance(expression, str) and expression.startswith('vars.'):
            name = expression.removeprefix('vars.')
            if name not in variables:
                raise InvalidConfigError(f'equivalence: undefined var {name!r}')
            values[key] = variables[name]
            del bindings[key]
    result[field] = values
    result['bind'] = bindings
    return result


def _agent_hooks(
    data: Document,
    agent: Document,
    registry: SectionRegistry | None,
    canonical_hooks: Document | None = None,
) -> list[JsonValue]:
    hooks = (
        canonical_hooks
        if canonical_hooks is not None
        else _mapping(_canonical_section(data, 'hooks', registry))
    )
    result = list[JsonValue]()
    for name in dict.fromkeys(
        str(value) for value in cast(list[JsonValue], agent.get('hooks', []))
    ):
        hook = _mapping(hooks.get(str(name), {}))
        result.append(_resolve_vars(hook, _section(agent, 'vars'), 'arguments'))
    return result


def _mcp(data: Document, agent: Document, legacy: bool) -> Document:
    raw = agent.get('mcp', {})
    refs = (
        {str(_mapping(value)['server']): _mapping(value) for value in raw}
        if isinstance(raw, list)
        else _mapping(raw)
    )
    result = dict[str, JsonValue]()
    for name, value in refs.items():
        ref = {'allow': value} if isinstance(value, list) else _mapping(value)
        server = _mapping(_section(data, 'mcp_servers').get(name, {}))
        result[name] = {
            'allow': ref.get('allow', [] if legacy else server.get('allow', [])),
            'delegate': ref.get(
                'delegate',
                [] if legacy else server.get('delegate', []),
            ),
            **_resolve_vars(_injection(server, ref), _section(agent, 'vars')),
            'server': {key: server.get(key) for key in ('transport', 'url', 'auth')},
        }
    return result


_MUNINN_SOURCE = {
    'list_tool': 'list_memory_notes',
    'read_tool': 'read_memory_note',
}
_V013_PATHS = {
    'globs.skill': 'Agents/skills/**/SKILL.md',
    'globs.command': 'Agents/commands/*.md',
    'globs.subagent': 'Agents/agents/*/PROMPT.md',
    'brief_path': 'Agents/AGENTS.md',
}
_V013_FOLDERS = ('Agents/skills/', 'Agents/commands/', 'Agents/agents/')


def _paths(source: Document, *, skills_only: bool) -> dict[str, str | None]:
    """The paths an MCP source states itself, None where v0.13 supplied one."""
    if skills_only:
        values = {'glob': source.get('glob')}
    else:
        globs = _section(source, 'globs')
        values = {
            f'globs.{kind}': globs.get(kind)
            for kind in ('skill', 'command', 'subagent')
        }
        values['brief_path'] = source.get('brief_path')
    return {
        field: None if value is None else str(value) for field, value in values.items()
    }


def private_channel_migration(
    source: Document,
    *,
    skills_only: bool,
) -> dict[str, tuple[str, str]]:
    """The one intended change: current Muninn cannot serve v0.13's implicit paths."""
    result = dict[str, tuple[str, str]]()
    for field, value in _paths(source, skills_only=skills_only).items():
        if value is None:
            old = _V013_PATHS['globs.skill' if field == 'glob' else field]
            result[field] = (old, old.replace('Agents/', 'Agents/@/', 1))
    return result


def private_channel_notes(data: Document) -> tuple[str, ...]:
    """What the operator is told about MCP paths in a v0.13 file."""
    skills = _section(data, 'skills')
    found = [
        (f'assets.sources.{name}', source, False)
        for name, source in _section(_section(data, 'assets'), 'sources').items()
    ]
    found += [
        (f'skills.sources.{name}', source, True)
        for name, source in _section(skills, 'sources').items()
    ]
    found.append(('skills.source', skills.get('source'), True))
    notes = list[str]()
    for where, source, skills_only in found:
        if not isinstance(source, dict) or source.get('kind', 'mcp') != 'mcp':
            continue
        moved = private_channel_migration(source, skills_only=skills_only)
        notes.extend(
            f'migration muninn-private-channel (not equivalent): {where}.{field}:'
            f' {old} -> {new}; current Muninn cannot serve the old path'
            for field, (old, new) in moved.items()
        )
        notes.extend(
            f'warning: {where}.{field} keeps {value}, which current Muninn cannot serve'
            for field, value in _paths(source, skills_only=skills_only).items()
            if value is not None
            and (value == _V013_PATHS['brief_path'] or value.startswith(_V013_FOLDERS))
        )
    return tuple(notes)


def _globs(prefix: str, source: Document) -> Document:
    return {
        'skill': f'{prefix}skills/**/SKILL.md',
        'command': f'{prefix}commands/*.md',
        'subagent': f'{prefix}agents/*/PROMPT.md',
        **_section(source, 'globs'),
    }


def _source(
    data: Document,
    name: JsonValue,
    variables: Document | None = None,
    *,
    legacy: bool,
) -> JsonValue:
    assets = _section(data, 'assets')
    sources = _section(assets, 'sources')
    skills = _section(data, 'skills')
    legacy_sources = dict(_section(skills, 'sources'))
    if isinstance(source := skills.get('source'), dict):
        legacy_sources['default'] = source
    legacy_source = str(name) not in sources and str(name) in legacy_sources
    source = sources.get(str(name), legacy_sources.get(str(name)))
    if not isinstance(source, dict):
        return source
    source = dict(source)
    source.setdefault('kind', 'mcp')
    if source['kind'] == 'filesystem':
        if legacy_source:
            source.setdefault('glob', '**/SKILL.md')
            source['globs'] = _globs('', source)
        else:
            source['globs'] = _globs('Agents/' if legacy else '', source)
            source.setdefault(
                'brief_path',
                _V013_PATHS['brief_path'] if legacy else 'AGENTS.md',
            )
    else:
        # A v0.13 MCP source meant Muninn's tools wherever it said nothing.
        if legacy and source['kind'] == 'mcp':
            for key, value in _MUNINN_SOURCE.items():
                source.setdefault(key, value)
            moved = private_channel_migration(source, skills_only=legacy_source)
            globs = dict(_section(source, 'globs'))
            for field, (_, new) in moved.items():
                if field.startswith('globs.'):
                    globs[field.removeprefix('globs.')] = new
                else:
                    source[field] = new
            if not legacy_source:
                source['globs'] = globs
        server = _mapping(
            _section(data, 'mcp_servers').get(str(source.get('server')), {}),
        )
        source.update(_injection(server, source))
        source['connection'] = {
            key: server.get(key) for key in ('transport', 'url', 'auth')
        }
    return _resolve_vars(source, variables) if variables is not None else source


def _assets(
    data: Document,
    agent: Document,
    legacy: bool,
    parent: str | None,
) -> Document:
    result = dict[str, JsonValue]()
    for kind in ('skills', 'commands', 'subagents', 'brief'):
        setting = _mapping(agent.get(kind, {}))
        enabled = (
            setting.get('enabled', False)
            if legacy
            else kind in cast(list[JsonValue], agent.get('assets', []))
        )
        if not enabled:
            continue
        name = setting.get('source') or 'default'
        entry = dict[str, JsonValue](
            source_config=_source(data, name, _section(agent, 'vars'), legacy=legacy),
            max_entries=_section(data, 'assets').get('max_entries', 256),
        )
        if kind == 'brief':
            entry.update(
                writable=setting.get('writable', False),
                writers=setting.get('writers', []),
            )
        else:
            entry['allow'] = setting.get('allow', [])
        if kind == 'subagents':
            entry['max_concurrency'] = setting.get('max_concurrency', 1)
        result[kind] = entry
    definitions = _section(_mapping(agent.get('subagents', {})), 'definitions')
    children = dict[str, JsonValue]()
    for name, raw in definitions.items():
        definition = _mapping(raw)
        model = definition.get('model')
        if legacy:
            resolved = (
                f'{parent.partition("/")[0]}/{model}'
                if model is not None and parent is not None
                else parent
            )
        else:
            resolved = model or parent
        children[name] = {
            'model': resolved,
            'turn_timeout': (
                _FLOAT_ADAPTER.validate_json(json.dumps(timeout), strict=True)
                if (timeout := definition.get('turn_timeout')) is not None
                else None
            ),
            **{
                key: definition.get(key)
                for key in (
                    'description',
                    'instructions',
                    'tools',
                    'max_iterations',
                    'max_completion_tokens',
                )
            },
        }
    result['inline_delegation'] = {
        'allow': _section(agent, 'subagents').get('allow', []),
        'max_concurrency': _section(agent, 'subagents').get('max_concurrency', 1),
    }
    result['definitions'] = children
    return result


def _permissions(value: JsonValue, aliases: dict[str, str]) -> JsonValue:
    if value is None:
        return {'all': True}
    if not isinstance(value, list):
        raise InvalidConfigError('equivalence.executors: expected an allow-list')
    return [_executor(entry, aliases) for entry in value]


def _plain(value: object) -> JsonValue:
    if isinstance(value, BaseModel):
        return _plain(value.model_dump(mode='python'))
    if isinstance(value, SecretStr):
        return value.get_secret_value()
    if isinstance(value, dict):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_plain(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _tool_settings(
    data: Document,
    name: str,
    aliases: dict[str, str],
    registry: SectionRegistry | None,
    cache: dict[str, Document] | None = None,
) -> Document:
    if cache is not None and name in cache:
        return cache[name]
    raw = _mapping(_section(data, 'tools').get(name, {}))
    tool = dict[str, JsonValue]({'kind': name, **copy.deepcopy(raw)})
    if isinstance(executors := tool.get('executors'), list):
        tool['executors'] = list[JsonValue](
            _executor(value, aliases) for value in executors
        )
    if registry is not None and 'tools' in registry:
        parsed = registry.specs['tools'].resolved.model_validate(
            {name: tool},
            strict=False,
        )
        tool = _mapping(_mapping(_plain(parsed))[name])
    excluded = {'kind', 'executors'}
    if tool.get('kind', name) in ('images', 'speech'):
        excluded.update(('model', 'vendor', 'api_key', 'base_url'))
    result = {key: value for key, value in tool.items() if key not in excluded}
    if cache is not None:
        cache[name] = result
    return result


def _tool_refs(
    data: Document,
    agent: Document,
    aliases: dict[str, str],
    registry: SectionRegistry | None,
    tool_cache: dict[str, Document] | None = None,
) -> list[JsonValue]:
    refs = agent.get('tools', [])
    if not isinstance(refs, list):
        raise InvalidConfigError('equivalence.tools: expected a list')
    result = list[JsonValue]()
    for value in refs:
        ref = {'name': value} if isinstance(value, str) else _mapping(value)
        name = str(ref['name'])
        tool = _mapping(_section(data, 'tools').get(name, {}))
        kind = tool.get('kind', name)
        overlays = {
            field: copy.deepcopy(ref.get(field, {}))
            for field in ('params', 'inject', 'bind')
        }
        if kind in ('runs', 'schedules'):
            for field in ('params', 'inject'):
                overlay = _mapping(overlays[field])
                if isinstance(executor := overlay.get('executor'), str):
                    overlay['executor'] = aliases.get(executor, executor)
        result.append(
            {
                'name': name,
                'kind': kind,
                'settings': _tool_settings(data, name, aliases, registry, tool_cache),
                **_resolve_vars(overlays, _section(agent, 'vars')),
            },
        )
    return result


def _routers(data: Document, legacy: bool) -> Document:
    result = dict[str, JsonValue]()
    for section in ('agents', 'channels', 'api_keys'):
        for name, value in _section(data, section).items():
            owner = _mapping(value)
            router = owner.get('router')
            if not isinstance(router, dict):
                continue
            engine = router.get('engine', 'llm')
            model = (
                _model(data, router, decision=engine == 'decision')
                if legacy
                else router.get('model') or _section(data, 'defaults').get('model')
            )
            shadow = router.get('shadow')
            shadow_model = (
                (_model(data, shadow, decision=True) if legacy else shadow.get('model'))
                if isinstance(shadow, dict)
                else None
            )
            result[f'{section}.{name}'] = {
                'candidates': router.get('allowed', [])
                if legacy
                else owner.get('agents', []),
                'model': model,
                'shadow': shadow_model,
                **{
                    key: router.get(key, 'llm' if key == 'engine' else None)
                    for key in (
                        'fallback',
                        'engine',
                        'history_turns',
                        'min_confidence',
                        'min_margin',
                    )
                },
            }
    return result


def _media(data: Document) -> Document:
    values = dict[str, JsonValue](
        (f'tools.{name}', value)
        for name, value in _section(data, 'tools').items()
        if isinstance(value, dict) and value.get('kind') in ('images', 'speech')
    )
    if isinstance(value := data.get('transcription'), dict):
        values['transcription'] = value
    result = dict[str, JsonValue]()
    for path, value in values.items():
        node = _mapping(value)
        vendor = node.get('kind' if path == 'transcription' else 'vendor', 'openai')
        result[path] = {
            'vendor': vendor,
            'model': node.get('model'),
            'api_key': node.get('api_key'),
            'base_url': node.get(
                'base_url',
                'https://generativelanguage.googleapis.com'
                if vendor == 'gemini'
                else 'https://api.openai.com',
            ),
        }
        if path == 'transcription':
            _mapping(result[path]).update(
                mode=node.get('mode', 'smart'),
                language_codes=node.get('language_codes', []),
            )
    return result


def _capabilities(data: Document, models: set[str], legacy: bool) -> Document:
    result = dict[str, JsonValue]()
    for reference in sorted(models):
        provider, _, model = reference.partition('/')
        setting = _mapping(_section(data, 'providers').get(provider, {}))
        if setting.get('type', setting.get('kind')) == 'decision':
            continue
        if legacy and isinstance(setting.get('models'), list):
            result[reference] = {
                field: model in cast(list[JsonValue], setting.get(old, []))
                for old, field in (
                    ('vision', 'vision'),
                    ('documents', 'documents'),
                    ('cache_control', 'cache'),
                )
            }
        else:
            models_config = setting.get('models', {})
            overrides = (
                _mapping(models_config.get(model, {}))
                if isinstance(models_config, dict)
                else {}
            )
            catalog = model_capabilities(model)
            result[reference] = {
                key: overrides.get(key, getattr(catalog, key, False))
                for key in ('vision', 'documents', 'cache')
            }
    return result


def _schema_value(value: JsonValue, schema: Document, root: Document) -> JsonValue:
    if isinstance(reference := schema.get('$ref'), str):
        schema = _mapping(_section(root, '$defs')[reference.rsplit('/', 1)[-1]])
    choices = schema.get('oneOf', schema.get('anyOf'))
    if isinstance(choices, list) and value is not None:
        options = [_mapping(option) for option in choices]
        if isinstance(value, dict):
            for option in options:
                target = (
                    _mapping(
                        _section(root, '$defs')[str(option['$ref']).rsplit('/', 1)[-1]],
                    )
                    if '$ref' in option
                    else option
                )
                properties = _section(target, 'properties')
                if any(
                    isinstance(field, dict)
                    and 'const' in field
                    and value.get(key) == field['const']
                    for key, field in properties.items()
                ):
                    return _schema_value(value, target, root)
        options = [option for option in options if option.get('type') != 'null']
        if options:
            return _schema_value(value, options[0], root)
    if isinstance(value, dict):
        properties = _section(schema, 'properties')
        if properties:
            result = copy.deepcopy(value)
            required = schema.get('required', [])
            required = required if isinstance(required, list) else []
            for key, raw in properties.items():
                field = _mapping(raw)
                if key not in result and key not in required:
                    if 'default' in field:
                        result[key] = copy.deepcopy(field['default'])
                    elif '$ref' in field or field.get('type') == 'object':
                        result[key] = {}
                    elif field.get('type') == 'array':
                        result[key] = []
                if key in result:
                    result[key] = _schema_value(result[key], field, root)
            return result
        if isinstance(child := schema.get('additionalProperties'), dict):
            return {
                key: _schema_value(item, child, root) for key, item in value.items()
            }
    if isinstance(value, list) and isinstance(child := schema.get('items'), dict):
        return [_schema_value(item, child, root) for item in value]
    return copy.deepcopy(value)


def _canonical_section(
    data: Document,
    name: str,
    registry: SectionRegistry | None,
) -> JsonValue:
    value = copy.deepcopy(data.get(name, {}))
    if name == 'channels' and isinstance(value, dict):
        value = dict[str, JsonValue](
            (
                key,
                {
                    field: item
                    for field, item in _mapping(entry).items()
                    if field != 'router'
                },
            )
            for key, entry in value.items()
        )
    if registry is not None and name in registry:
        model = registry.specs[name].resolved
        try:
            value = _plain(model.model_validate_json(json.dumps(value)))
        except ValidationError:
            schema = model.model_json_schema()
            value = _schema_value(value, schema, schema)
    if name == 'channels' and isinstance(value, dict):
        return {
            key: {
                field: item
                for field, item in _mapping(entry).items()
                if field != 'router'
            }
            for key, entry in value.items()
        }
    return value


def _connections(data: Document) -> Document:
    result = dict[str, JsonValue]()
    for name, value in _section(data, 'providers').items():
        provider = _mapping(value)
        kind = provider.get('type', 'llm')
        models = provider.get('models')
        connection = dict[str, JsonValue](
            type=kind,
            adapter=provider.get('adapter'),
            api_key=provider.get('api_key'),
        )
        connection['models'] = (
            list[JsonValue](sorted(str(model) for model in models))
            if isinstance(models, (list, dict))
            else None
        )
        if kind == 'decision':
            connection.update(
                url=provider.get('url'),
                timeout=_duration(provider.get('timeout', 3)),
            )
        else:
            connection['base_url'] = provider.get('base_url')
        result[name] = connection

    return result


def _api_access(data: Document) -> Document:
    result = dict[str, JsonValue]()
    for name, raw in _section(data, 'api_keys').items():
        key = _mapping(raw)
        tools = key.get('tools')
        result[name] = {
            'token': key.get('token'),
            'agents': key.get('agents', []),
            'agent': key.get('agent'),
            'messages': key.get('messages'),
            'models': key.get('models', []),
            'deny': _mapping(tools).get('deny', []) if isinstance(tools, dict) else [],
        }
    return result


def _global_sources(data: Document, legacy: bool) -> Document:
    names = set(_section(_section(data, 'assets'), 'sources')) | set(
        _section(_section(data, 'skills'), 'sources'),
    )
    if isinstance(_section(data, 'skills').get('source'), dict):
        names.add('default')
    return {name: _source(data, name, legacy=legacy) for name in sorted(names)}


def _project(
    data: Document,
    legacy: bool,
    aliases: dict[str, str],
    registry: SectionRegistry | None = None,
) -> Document:
    agents = dict[str, JsonValue]()
    models = set[str]()
    canonical_hooks = _mapping(_canonical_section(data, 'hooks', registry))
    tool_cache = dict[str, Document]()
    default = _model(data, {}) if legacy else _section(data, 'defaults').get('model')
    if isinstance(default, str):
        models.add(default)
    for name, value in _section(data, 'agents').items():
        agent = _mapping(value)
        chain = _chain(data, agent, legacy, aliases)
        api = [
            str(entry['api'])
            for value in chain
            if isinstance(entry := value, dict) and isinstance(entry.get('api'), str)
        ]
        parent = (
            api[0]
            if api
            else (
                _model(data, agent)
                if legacy
                else cast(str | None, _section(data, 'defaults').get('model'))
            )
        )
        compaction_model = _model(data, agent) if legacy else parent
        if compaction_model is not None:
            models.add(compaction_model)
        models.update(api)
        assets = _assets(data, agent, legacy, parent)
        for child in _section(assets, 'definitions').values():
            if isinstance(child, dict) and isinstance(model := child.get('model'), str):
                models.add(model)
        agents[name] = {
            'chain': chain,
            'compaction_model': compaction_model,
            'effort': agent.get('effort'),
            'budget': _budget(agent, _section(data, 'defaults')),
            'tools': _tool_refs(data, agent, aliases, registry, tool_cache),
            'mcp': _mcp(data, agent, legacy),
            'assets': assets,
            'hooks': _agent_hooks(data, agent, registry, canonical_hooks),
            **{
                key: agent.get(key)
                for key in ('description', 'instructions', 'instructions_file')
            },
        }
    for provider_name, value in _section(data, 'providers').items():
        provider = _mapping(value)
        declared = provider.get('models')
        if provider.get('type', 'llm') != 'decision' and isinstance(
            declared,
            (list, dict),
        ):
            models.update(f'{provider_name}/{model}' for model in declared)
    routers = _routers(data, legacy)
    for value in routers.values():
        router = _mapping(value)
        models.update(
            model
            for key in ('model', 'shadow')
            if isinstance(model := router.get(key), str)
        )
    permissions = dict[str, JsonValue]()
    permission_tools = copy.deepcopy(_section(data, 'tools'))
    for value in agents.values():
        refs = _mapping(value).get('tools', [])
        if isinstance(refs, list):
            for ref in refs:
                tool = _mapping(ref)
                name = str(tool['name'])
                permission_tools.setdefault(name, {'kind': tool['kind']})
    for name, value in permission_tools.items():
        tool = _mapping(value)
        if tool.get('kind', name) in ('runs', 'schedules'):
            permissions[f'tools.{name}'] = _permissions(
                tool.get('executors', [] if legacy else None),
                aliases,
            )
    for name, value in _section(data, 'api_keys').items():
        key = _mapping(value)
        runs = key.get('runs')
        permissions[f'api_keys.{name}'] = (
            _permissions(
                _mapping(runs).get('executors', [] if legacy else None),
                aliases,
            )
            if isinstance(runs, dict)
            else {'enabled': False}
        )
    runners = dict[str, JsonValue](
        (
            name,
            {key: value for key, value in _mapping(raw).items() if key != 'executors'},
        )
        for name, raw in _section(data, 'runners').items()
    )
    used_hooks = set[str]()
    used_sources = set[str]()
    for value in _section(data, 'agents').values():
        agent = _mapping(value)
        used_hooks.update(
            str(name) for name in cast(list[JsonValue], agent.get('hooks', []))
        )
        for kind in ('skills', 'commands', 'subagents', 'brief'):
            setting = _section(agent, kind)
            if (
                setting.get('enabled', False)
                if legacy
                else kind in cast(list[JsonValue], agent.get('assets', []))
            ):
                used_sources.add(str(setting.get('source') or 'default'))
    unused_hooks = {
        name: value for name, value in canonical_hooks.items() if name not in used_hooks
    }
    return {
        'agents': agents,
        'capabilities': _capabilities(data, models, legacy),
        'routers': routers,
        'permissions': permissions,
        'runners': runners,
        'media': _media(data),
        'api_access': _api_access(data),
        'connections': _connections(data),
        'localization_defaults': {
            key: _section(data, 'defaults').get(key) for key in ('locale', 'time_zone')
        },
        'routing_defaults': {
            key: _section(data, 'defaults').get(key)
            for key in ('router_prompt', 'router_instructions')
        },
        'sections': {
            key: _canonical_section(data, key, registry)
            for key in (
                'limits',
                'blobs',
                'compaction',
                'triggers',
                'channels',
            )
        },
        'unused_hooks': unused_hooks,
        'asset_sources': {
            name: source
            for name, source in _global_sources(data, legacy).items()
            if name not in used_sources
        },
        'asset_max_entries': _section(data, 'assets').get('max_entries', 256),
        'asset_limits': {
            key: _section(data, 'assets').get(key, default)
            for key, default in (
                ('max_file_bytes', 65536),
                ('max_files', 64),
                ('max_description', 300),
                ('max_descriptions', 12000),
            )
        },
        'mcp_connections': {
            name: {
                key: _mapping(server).get(key) for key in ('transport', 'url', 'auth')
            }
            for name, server in _section(data, 'mcp_servers').items()
        },
    }


def project_legacy(
    data: Document,
    *,
    rename_executors: bool = False,
    registry: SectionRegistry | None = None,
) -> Document:
    legacy = _mapping(_references(data))
    return _project(legacy, True, _aliases(legacy, rename_executors), registry)


def project_current(
    data: Document,
    *,
    registry: SectionRegistry | None = None,
) -> Document:
    current = _normalize_v2(copy.deepcopy(data))
    if _section(current, 'defaults').get('model') is not None or any(
        isinstance(agent, dict) and 'use' in agent
        for agent in _section(current, 'agents').values()
    ):
        _normalize_use(current)
    _normalize_media(current)
    _normalize_executors(current)
    for agent in _section(current, 'agents').values():
        if not isinstance(agent, dict):
            continue
        refs = _section(agent, 'mcp')
        for name, value in refs.items():
            ref = {'allow': value} if isinstance(value, list) else _mapping(value)
            server = _mapping(_section(current, 'mcp_servers').get(name, {}))
            refs[name] = {
                **ref,
                **{
                    field: ref.get(field, server.get(field, []))
                    for field in ('allow', 'delegate')
                },
            }
    if registry is not None:
        for spec in registry:
            if spec.key in ('agents', 'defaults') and spec.key in current:
                parsed = spec.resolved.model_validate_json(
                    json.dumps(current[spec.key]),
                )
                current[spec.key] = json.loads(parsed.model_dump_json())
    return _project(current, False, {}, registry)


_SECRET_FIELDS = frozenset(
    (
        'api_key',
        'auth',
        'token',
        'secret',
        'secret_token',
        'endpoint',
        'headers',
        'instructions',
        'instructions_file',
        'summary_prompt',
    ),
)


def _display(value: JsonValue, path: str) -> JsonValue:
    if isinstance(value, dict):
        return {key: _display(item, f'{path}.{key}') for key, item in value.items()}
    if isinstance(value, list):
        return [_display(item, path) for item in value]
    if (
        any(part in _SECRET_FIELDS for part in path.split('.'))
        and value is not None
        and not (
            isinstance(value, str)
            and re.fullmatch(r'\$\{[A-Za-z_][A-Za-z0-9_]*\}', value)
        )
    ):
        return '<redacted>'
    return value


def _differences(
    old: JsonValue,
    new: JsonValue,
    path: str = '',
    *,
    stringify: bool = False,
) -> Iterator[str]:
    if isinstance(old, dict) and isinstance(new, dict):
        for key in sorted(old.keys() | new.keys()):
            field = f'{path}.{key}' if path else key
            if key not in old or key not in new:
                yield f'{field}: old={_display(old.get(key, "<missing>"), field)!r}, new={_display(new.get(key, "<missing>"), field)!r}'
            else:
                yield from _differences(
                    old[key],
                    new[key],
                    field,
                    stringify=stringify
                    or (
                        key == 'arguments'
                        and old.get('kind') in ('http', 'shell')
                        and old.get('kind') == new.get('kind')
                    ),
                )
    elif isinstance(old, list) and isinstance(new, list) and len(old) == len(new):
        for index, (before, after) in enumerate(zip(old, new, strict=True)):
            yield from _differences(
                before,
                after,
                f'{path}[{index}]',
                stringify=stringify,
            )
    elif not same_value(old, new, stringify=stringify):
        hint = (
            '; add an API entry to use or change defaults.model'
            if path.endswith('.compaction_model')
            else ''
        )
        yield f'{path}: old={_display(old, path)!r}, new={_display(new, path)!r}{hint}'


def compare_projections(old: Document, new: Document) -> None:
    if differences := list(_differences(old, new)):
        raise InvalidConfigError(
            'upgrade changes runtime behavior:\n' + '\n'.join(differences),
        )


def compress_runtime_defaults(
    document: Document,
    registry: SectionRegistry,
) -> Document:
    result = copy.deepcopy(document)
    before = project_current(result, registry=registry)
    locations = [(_section(result, 'defaults'), 'defaults')]
    for section in ('channels', 'api_keys'):
        for raw in _section(result, section).values():
            if isinstance(raw, dict) and isinstance(router := raw.get('router'), dict):
                locations.append((router, 'router'))
    for node, kind in locations:
        for key in list(node):
            if (kind == 'router' and key != 'model') or (
                kind == 'defaults' and key not in _budget({}, {})
            ):
                continue
            if kind == 'defaults':
                effective = (
                    _duration(node[key])
                    if key in ('turn_timeout', 'tool_timeout')
                    else node[key]
                )
                if not same_value(effective, _budget({}, {})[key]):
                    continue
            candidate = node.pop(key)
            try:
                compare_projections(before, project_current(result, registry=registry))
                equivalent = True
            except ConfigError, ValidationError:
                equivalent = False
            if not equivalent:
                node[key] = candidate
    return result
