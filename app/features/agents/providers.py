from datetime import timedelta
from typing import override

from app.contracts.runs import LocalRunsContract, TurnDelegateContract
from app.core.config.registry import HuginnConfig
from app.core.providers.command import CommandProvider
from app.core.providers.config import ConfigProvider
from app.core.providers.decision import DecisionProvider
from app.core.providers.llm import LLMProvider
from app.core.providers.temporal import ClockProvider
from lib.command import CommandContract
from lib.concurrency import TaskSupervisor
from lib.container import ContainerContract, ProviderContract
from lib.decision import DecisionContract
from lib.llm import LLMContract
from lib.observability import Logger
from lib.temporal import ClockContract

from .config import AGENTS, DEFAULTS, DefaultsConfig
from .contracts import (
    EventHooks,
    HookRegistry,
    HookSource,
    ScopedCommandsServiceContract,
    SubagentServiceContract,
    ToolGate,
    ToolSource,
    ToolSourceRegistry,
    TranscriptServiceContract,
    TurnServiceContract,
    WorkflowServiceContract,
)
from .router import Router
from .services import SubagentRunner, TurnHandler

# NOTE: a shadow decision is advisory, so only a few run at once against a slow
# gateway and shutdown does not wait long for the rest
_SHADOW_LIMIT = 8
_SHADOW_GRACE = timedelta(seconds=5)


def _defaults(container: ContainerContract) -> DefaultsConfig:
    return container.resolve(HuginnConfig).section(DEFAULTS)


def _router(container: ContainerContract) -> Router:
    config = container.resolve(HuginnConfig)
    defaults = _defaults(container)
    return Router(
        config.section(AGENTS).root,
        container.resolve(LLMContract),
        defaults,
        defaults.router_prompt,
        decisions=container.resolve(DecisionContract),
        shadows=TaskSupervisor(
            limit=_SHADOW_LIMIT,
            grace=_SHADOW_GRACE,
            logger=container.resolve(Logger).bind(component='router'),
        ),
        logger=container.resolve(Logger),
    )


def _turns(container: ContainerContract) -> TurnHandler:
    defaults = _defaults(container)
    return TurnHandler(
        llm=container.resolve(LLMContract),
        router=container.resolve(Router),
        sources=container.resolve(ToolSourceRegistry),
        hooks=container.resolve(HookRegistry),
        commands=container.resolve(ScopedCommandsServiceContract)
        if container.bound(ScopedCommandsServiceContract)
        else None,
        # NOTE: bound by the workflows feature; without it no command starts one
        workflows=container.resolve(WorkflowServiceContract)
        if container.bound(WorkflowServiceContract)
        else None,
        store=container.resolve(TranscriptServiceContract),
        clock=container.resolve(ClockContract),
        defaults=defaults,
        default_max_completion_tokens=defaults.max_completion_tokens,
        logger=container.resolve(Logger),
        gate=container.resolve(ToolGate) if container.bound(ToolGate) else None,
        events=container.resolve(EventHooks) if container.bound(EventHooks) else None,
        # NOTE: bound by the runs feature; without it a runner runtime agent cannot answer
        delegate=container.resolve(TurnDelegateContract)
        if container.bound(TurnDelegateContract)
        else None,
        # NOTE: bound by the runs feature; without it a native turn is no run
        runs=container.resolve(LocalRunsContract)
        if container.bound(LocalRunsContract)
        else None,
    )


class AgentProvider(ProviderContract):
    dependencies = (ClockProvider, ConfigProvider, LLMProvider, DecisionProvider)

    @override
    def __call__(self, container: ContainerContract) -> None:
        container.bind(
            ToolSourceRegistry,
            factory=lambda c: ToolSourceRegistry(lambda: c.collect(ToolSource)),
            shared=True,
        )
        container.bind(
            HookRegistry,
            factory=lambda c: HookRegistry(lambda: c.collect(HookSource)),
            shared=True,
        )
        container.bind(Router, factory=_router, shared=True)
        container.bind(
            SubagentServiceContract,
            factory=lambda c: SubagentRunner(
                c.resolve(LLMContract),
                c.resolve(ClockContract),
                logger=c.resolve(Logger),
            ),
            shared=True,
        )


class TurnProvider(ProviderContract):
    dependencies = (AgentProvider,)

    @override
    def __call__(self, container: ContainerContract) -> None:
        container.bind(TurnServiceContract, factory=_turns)


class RouterCommandProvider(ProviderContract):
    dependencies = (AgentProvider, CommandProvider)

    @override
    def __call__(self, container: ContainerContract) -> None:
        from .router_commands import cli

        container.resolve(CommandContract).mount('router', cli)
