import re
from dataclasses import dataclass, replace
from typing import override

from pydantic import JsonValue

from app.contracts.workflows import WorkflowStart
from app.core.config.registry import HuginnConfig
from app.features.agents.config import AGENTS, AgentConfig
from app.features.agents.contracts import CommandInfo, ScopedCommandsServiceContract
from app.features.agents.entities import (
    RoutingPolicy,
    TurnPrompt,
    TurnRequest,
    TurnScope,
)
from app.features.agents.exceptions import ScopedCommandError
from app.features.assets.config import AssetsConfig
from app.features.assets.contracts import AssetsServiceContract
from app.features.assets.entities import AssetMeta
from app.features.workflows.contracts import WorkflowCatalogServiceContract
from app.features.workflows.entities import WorkflowMeta
from app.features.workflows.exceptions import WorkflowError
from lib.observability import Logger

_COMMAND = re.compile(r'^/([^\s/@]+)(?:@[A-Za-z0-9_]+)?(?:\s+([\s\S]*))?$')


@dataclass(frozen=True)
class ScopedCommand:
    meta: AssetMeta | WorkflowMeta
    binding: dict[str, JsonValue]
    agents: frozenset[str]

    @property
    def description(self) -> str:
        return (
            self.meta.description
            if isinstance(self.meta, WorkflowMeta)
            else str(self.meta.frontmatter['description'])
        )

    def same(self, other: ScopedCommand) -> bool:
        return (
            type(self.meta) is type(other.meta)
            and self.meta.source == other.meta.source
            and self.meta.path == other.meta.path
            and self.binding == other.binding
        )


def command_scope(request: TurnRequest, agent: str) -> TurnScope:
    prompt = request.prompts[-1]
    consistent = (
        len(
            {
                (item.account, item.handle, item.memory_scope)
                for item in request.prompts
            },
        )
        == 1
    )
    return TurnScope(
        agent=agent,
        actor=prompt.actor,
        channel=request.channel,
        chat=request.chat,
        thread_key=request.thread_key,
        account=prompt.account if consistent else None,
        handle=prompt.handle if consistent else None,
        memory_scope=prompt.memory_scope if consistent else None,
    )


class ScopedCommands(ScopedCommandsServiceContract):
    def __init__(
        self,
        config: HuginnConfig,
        settings: AssetsConfig,
        assets: AssetsServiceContract,
        reserved: frozenset[str],
        *,
        logger: Logger,
        workflows: WorkflowCatalogServiceContract | None = None,
    ) -> None:
        self.workflows = workflows
        self.logger = logger.bind(component='commands')
        self.config = config
        self.settings = settings
        self.assets = assets
        self.reserved = reserved

    def _agents(self, policy: RoutingPolicy) -> frozenset[str]:
        if policy.allowed:
            return policy.allowed
        if policy.selection is not None and policy.selection.allowed:
            return policy.selection.allowed
        if policy.agent is not None:
            return frozenset({policy.agent})
        return frozenset()

    async def _templates(
        self,
        name: str,
        agent: AgentConfig,
        scope: TurnScope,
    ) -> list[ScopedCommand]:
        if 'commands' not in agent.assets:
            return []
        source = agent.commands.source or 'default'
        binding = self.settings.binding(source, scope)
        if binding is None:
            return []
        commands = []
        for meta in await self.assets.inventory(source, 'command', binding):
            if agent.commands.allow and meta.name not in agent.commands.allow:
                continue
            description = meta.frontmatter.get('description')
            if not isinstance(description, str) or not description.strip():
                self.logger.warning(
                    'Skipping command with invalid description source=%s path=%s',
                    source,
                    meta.path,
                )
                continue
            commands.append(ScopedCommand(meta, binding, frozenset({name})))
        return commands

    async def _runnable(self, name: str, scope: TurnScope) -> list[ScopedCommand]:
        if self.workflows is None:
            return []
        return [
            ScopedCommand(meta, meta.binding, frozenset({name}))
            for meta in await self.workflows.inventory(name, scope)
        ]

    async def _available(self, request: TurnRequest) -> dict[str, ScopedCommand]:
        if not request.prompts:
            return {}
        configured = self.config.section(AGENTS).root
        found = dict[str, ScopedCommand]()
        # A conflicting name is withheld everywhere; other commands stay usable.
        conflicts = set[str]()
        for name in sorted(self._agents(request.policy)):
            agent = configured.get(name)
            if agent is None:
                continue
            scope = command_scope(request, name).model_copy(update={'vars': agent.vars})
            for command in (
                *await self._templates(name, agent, scope),
                *await self._runnable(name, scope),
            ):
                meta = command.meta
                if meta.name in self.reserved:
                    self.logger.warning(
                        'Skipping command %r in source %s: it conflicts with a built-in command',
                        meta.name,
                        meta.source,
                    )
                    continue
                previous = found.get(meta.name)
                if previous is None:
                    found[meta.name] = command
                elif previous.same(command):
                    found[meta.name] = replace(
                        previous,
                        agents=previous.agents | {name},
                    )
                else:
                    self.logger.warning(
                        'Withholding command %r: it is ambiguous across sources or scopes',
                        meta.name,
                    )
                    conflicts.add(meta.name)
        # A metadata target must belong to the same resolved source and scope.
        return {
            name: command
            for name, command in found.items()
            if name not in conflicts
            and (
                isinstance(command.meta, WorkflowMeta)
                or self._target(command.meta, command.agents) is not False
            )
        }

    def _target(self, meta: AssetMeta, agents: frozenset[str]) -> str | bool | None:
        target = meta.frontmatter.get('agent')
        # Whoever can write the library could pick the agent, so yaml must allow it.
        if target is None or not self.settings.sources[meta.source].command_agent_field:
            return None
        return target if isinstance(target, str) and target in agents else False

    @override
    def enabled(self, policy: RoutingPolicy) -> bool:
        configured = self.config.section(AGENTS).root
        return any(
            (agent := configured.get(name)) is not None
            and (
                'commands' in agent.assets
                or (self.workflows is not None and self.workflows.enabled(name))
            )
            for name in self._agents(policy)
        )

    @override
    async def inventory(self, request: TurnRequest) -> tuple[CommandInfo, ...]:
        return tuple(
            CommandInfo(name, entry.description)
            for name, entry in sorted((await self._available(request)).items())
        )

    async def _start(
        self,
        meta: WorkflowMeta,
        prompt: TurnPrompt,
        arguments: str,
    ) -> WorkflowStart:
        if self.workflows is None:
            raise ScopedCommandError('command.not_found', name=meta.name)
        try:
            workflow = await self.workflows.prepare(meta, arguments, prompt.source)
        except WorkflowError as error:
            raise ScopedCommandError(
                'command.workflow_refused',
                name=meta.name,
                reason=str(error),
            ) from error
        if workflow is None:
            raise ScopedCommandError('command.not_found', name=meta.name)
        return workflow

    @override
    async def resolve(self, request: TurnRequest) -> TurnRequest:
        if not request.prompts or not self.enabled(request.policy):
            return request
        mixed = (
            len(
                {
                    (prompt.account, prompt.handle, prompt.memory_scope)
                    for prompt in request.prompts
                },
            )
            > 1
        )
        expanded = []
        allowed = self._agents(request.policy)
        target = None
        workflow = None
        changed = False
        for prompt in request.prompts:
            match = _COMMAND.fullmatch(prompt.text) if prompt.origin == 'user' else None
            if match is None or match[1] in self.reserved:
                expanded.append(prompt)
                continue
            name, args = match[1], match[2] or ''
            single = request.model_copy(update={'prompts': (prompt,)})
            try:
                command = (await self._available(single)).get(name)
            except Exception as error:
                self.logger.warning('Could not list personal commands for /%s', name)
                raise ScopedCommandError('command.inventory_unavailable') from error
            if command is None:
                # Leading-slash text is ordinary input unless it names a command;
                # channels with a command syntax report unknown names themselves.
                expanded.append(prompt)
                continue
            if mixed:
                raise ScopedCommandError('command.scope_mixed')
            if isinstance(command.meta, WorkflowMeta):
                if prompt.interaction_id is not None:
                    # A choice the model wrote is no request to start a workflow.
                    expanded.append(prompt)
                    continue
                if len(request.prompts) > 1:
                    raise ScopedCommandError('command.workflow_alone', name=name)
                workflow = await self._start(command.meta, prompt, args)
                allowed &= command.agents
                expanded.append(prompt)
                changed = True
                continue
            asset = await self.assets.load(
                command.meta.source,
                'command',
                name,
                command.binding,
            )
            if asset is None:
                raise ScopedCommandError('command.not_found', name=name)
            description = asset.meta.frontmatter.get('description')
            if not isinstance(description, str) or not description.strip():
                raise ScopedCommandError('command.metadata_invalid', name=name)
            selected = self._target(asset.meta, command.agents)
            if selected is False:
                raise ScopedCommandError('command.agent_unauthorized', name=name)
            if isinstance(selected, str):
                if target is not None and target != selected:
                    raise ScopedCommandError('command.agents_mixed')
                target = selected
                allowed &= {selected}
            else:
                allowed &= command.agents
            body = (
                asset.body.replace('$ARGUMENTS', args)
                if '$ARGUMENTS' in asset.body
                else asset.body + ('\n\n' + args if args else '')
            )
            expanded.append(
                prompt.model_copy(
                    update={
                        'text': body,
                        'original_text': prompt.text,
                        'origin': 'template',
                    },
                ),
            )
            changed = True
        if not changed:
            return request
        if not allowed or (target is not None and target not in allowed):
            raise ScopedCommandError('command.no_common_agent')
        selection = request.policy.selection
        if selection is not None:
            candidates = allowed & (selection.allowed or allowed)
            if not candidates:
                raise ScopedCommandError('command.router_unavailable')
            selection = selection.model_copy(
                update={
                    'allowed': candidates,
                    'fallback': selection.fallback
                    if selection.fallback in candidates
                    else min(candidates),
                },
            )
        fixed = target or request.policy.agent
        if fixed is not None and fixed not in allowed:
            raise ScopedCommandError('command.agent_unavailable')
        return request.model_copy(
            update={
                'prompts': tuple(expanded),
                'workflow': workflow,
                'policy': RoutingPolicy(
                    agent=fixed,
                    allowed=allowed,
                    selection=selection,
                ),
            },
        )
