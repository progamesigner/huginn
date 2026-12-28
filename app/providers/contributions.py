from collections.abc import Mapping
from typing import override

from pydantic import BaseModel

from app.contracts.channels import (
    ChannelNotifierContract,
    TurnInputsContract,
)
from app.contracts.runs import (
    CardQueueContract,
    LocalRunsContract,
    QueuedTurn,
    RunOrigin,
    ScheduledTurnContract,
    TurnSource,
    WorkerToolsContract,
)
from app.core.claims import unscripted
from app.core.config.limits import LIMITS
from app.core.config.providers import PROVIDERS
from app.core.config.registry import HuginnConfig, SectionSpec
from app.core.localization import config_localization_defaults
from app.core.providers.config import ConfigProvider
from app.features.agents.config import build_sections as agent_sections
from app.features.agents.contracts import (
    EventHooks,
    HookSource,
    ScopedCommandsServiceContract,
    SubagentServiceContract,
    ToolGate,
    ToolSource,
    TurnServiceContract,
)
from app.features.agents.providers import AgentProvider
from app.features.assets.config import (
    ASSETS,
    AssetsConfig,
    MCPAssetSourceConfig,
    asset_settings,
)
from app.features.assets.contracts import AssetsServiceContract
from app.features.assets.providers import AssetsProvider
from app.features.auth.config import build_sections as auth_sections
from app.features.auth.providers import AuthProvider
from app.features.blobs.config import BLOBS
from app.features.blobs.contracts import BlobReferenceSource, BlobServiceContract
from app.features.blobs.providers import BlobProvider
from app.features.briefs.providers import BriefsProvider
from app.features.briefs.tools import BriefToolSource
from app.features.channels.config import CHANNELS
from app.features.channels.config import build_sections as channel_sections
from app.features.channels.handlers import CommandHandlers
from app.features.channels.providers import ChannelProvider
from app.features.channels.registry import (
    ChannelKind,
    ChannelRegistry,
    Command,
    CommandRegistry,
)
from app.features.channels.scoped_commands import ScopedCommands
from app.features.channels.telegram.actor import TelegramChatActor
from app.features.channels.telegram.config import TelegramChannelConfig
from app.features.conversations.config import COMPACTION
from app.features.conversations.contracts import ConversationServiceContract
from app.features.conversations.providers import ConversationProvider
from app.features.conversations.services import ConversationBlobReferences
from app.features.hooks.config import DOCUMENT_HOOKS, HOOKS
from app.features.hooks.providers import HooksProvider
from app.features.hooks.sources.configured import ConfiguredHookSource
from app.features.identities.contracts import (
    IdentityLinkingServiceContract,
    IdentityManagementServiceContract,
    IdentityResolutionServiceContract,
)
from app.features.identities.providers import IdentityProvider
from app.features.interactions.contracts import InteractionServiceContract
from app.features.interactions.providers import InteractionProvider
from app.features.mcp.bridge import BriefGuard, library_key
from app.features.mcp.config import DYNAMIC_MCP, MCP_SERVERS, MCPServerConfig
from app.features.mcp.dynamic import DynamicMCPToolSource
from app.features.mcp.entities import MUTATING_TOOLS
from app.features.mcp.providers import MCPProvider
from app.features.mcp.sources import MCPToolSource
from app.features.mcp.worker import WorkerTools
from app.features.messages.providers import http_source
from app.features.notices.providers import render_text
from app.features.permissions.config import PERMISSIONS
from app.features.permissions.contracts import DocumentServiceContract
from app.features.permissions.documents import server_documents
from app.features.permissions.providers import PermissionProvider
from app.features.permissions.services import PermissionGate
from app.features.permissions.tools import ConfigDocumentToolSource
from app.features.runs.config import build_sections as run_sections
from app.features.runs.contracts import RunServiceContract, ScheduleServiceContract
from app.features.runs.handlers import resume_handler
from app.features.runs.inputs import TurnInputs
from app.features.runs.providers import RunProvider
from app.features.skills.config import SKILLS, effective_skills
from app.features.skills.providers import SkillsProvider
from app.features.skills.repositories import SkillRepositories
from app.features.skills.tools import SkillToolSource
from app.features.subagents.providers import SubagentsProvider
from app.features.subagents.tools import SubagentToolSource
from app.features.tasks.config import TASKS
from app.features.tasks.contracts import TaskServiceContract
from app.features.tasks.handlers import digest_handler, waiting_handler
from app.features.tasks.providers import TaskProvider
from app.features.tasks.sources.briefs import TaskBriefSource
from app.features.tools.artifacts import ArtifactWriter
from app.features.tools.browser.config import BrowserToolConfig
from app.features.tools.browser.sessions import BrowserSessions
from app.features.tools.browser.tool import BrowserTool, build_browser
from app.features.tools.config import TOOLS
from app.features.tools.config import build_sections as tool_sections
from app.features.tools.document.config import DocumentToolConfig
from app.features.tools.document.tool import ReadDocumentTool, build_read_document
from app.features.tools.fetch.config import FetchToolConfig
from app.features.tools.fetch.tool import FetchTool, build_fetch
from app.features.tools.images.config import ImageToolConfig
from app.features.tools.images.repositories import ImageRepository
from app.features.tools.images.tool import ImageTool, build_images
from app.features.tools.interactions.tool import (
    AskUserTool,
    AskUserToolConfig,
    PresentOptionsTool,
    PresentOptionsToolConfig,
    ProposeActionTool,
    ProposeActionToolConfig,
    ReactTool,
    ReactToolConfig,
    ReplySegmentTool,
    ReplySegmentToolConfig,
    build_ask_user,
    build_present_options,
    build_propose_action,
    build_react,
    build_reply_segment,
)
from app.features.tools.providers import ToolProvider
from app.features.tools.registry import ToolKind, ToolRegistry
from app.features.tools.runs.config import RunsToolConfig
from app.features.tools.runs.jobs import answer_job
from app.features.tools.runs.tool import RunsTool, build_runs
from app.features.tools.schedules.runner import ScheduledTurnRunner
from app.features.tools.schedules.tool import (
    SchedulesTool,
    SchedulesToolConfig,
    build_schedules,
)
from app.features.tools.sources import ConfiguredToolSource
from app.features.tools.speech.config import SpeechToolConfig
from app.features.tools.speech.repositories import SpeechRepository
from app.features.tools.speech.tool import SpeechTool, build_speech
from app.features.tools.tasks.tool import TasksTool, TasksToolConfig, build_tasks
from app.features.tools.websearch.config import WebSearchToolConfig
from app.features.tools.websearch.repositories import WebSearchRepository
from app.features.tools.websearch.tool import WebSearchTool, build_websearch
from app.features.tools.writing.config import WritingToolConfig
from app.features.tools.writing.tool import WriteDocumentTool, build_write_document
from app.features.triggers.callbacks import (
    CallbackToolConfig,
    CreateCallbackTool,
    build_create_callback,
)
from app.features.triggers.config import TRIGGERS
from app.features.triggers.contracts import CallbackServiceContract
from app.features.triggers.providers import TriggerProvider, trigger_source
from app.features.workflows.config import WORKFLOWS
from app.features.workflows.contracts import WorkflowCatalogServiceContract
from app.features.workflows.providers import WorkflowsProvider
from lib.container import ContainerContract, ProviderContract
from lib.database import DatabaseContract
from lib.guid import GUIDContract
from lib.http import HTTPClientContract
from lib.mcp import MCPClientContract
from lib.observability import Logger
from lib.temporal import ClockContract

# NOTE: every registry is filled here, at the composition root, so a feature never
# reaches into another's registry and every registry is built once and left alone


def _section(
    container: ContainerContract,
    spec: SectionSpec[BaseModel],
) -> None:
    container.contribute(SectionSpec, lambda _: spec)


class CoreContributions(ProviderContract):
    dependencies = (ConfigProvider,)

    @override
    def __call__(self, container: ContainerContract) -> None:
        _section(container, PROVIDERS)
        _section(container, LIMITS)


class AgentContributions(ProviderContract):
    dependencies = (AgentProvider,)

    @override
    def __call__(self, container: ContainerContract) -> None:
        for spec in agent_sections():
            _section(container, spec)


class AuthContributions(ProviderContract):
    dependencies = (AuthProvider,)

    @override
    def __call__(self, container: ContainerContract) -> None:
        for spec in auth_sections():
            _section(container, spec)


def _jobs(container: ContainerContract) -> TurnSource:
    async def answer(turn: QueuedTurn) -> None:
        await answer_job(
            turn,
            container.resolve(TurnServiceContract),
            container.resolve(IdentityResolutionServiceContract),
        )

    return TurnSource(
        'job:',
        lambda: container.bound(TurnServiceContract),
        answer,
        unscripted,
    )


def _continuations(container: ContainerContract) -> TurnSource:
    async def answer(turn: QueuedTurn) -> None:
        await container.resolve(ScheduledTurnContract).answer(
            turn.claim,
            turn.prompt,
            RunOrigin.model_validate(turn.origin, strict=False),
        )

    return TurnSource(
        'continuation:',
        lambda: container.bound(ScheduledTurnContract),
        answer,
        unscripted,
    )


def _schedules(container: ContainerContract) -> TurnSource:
    return TurnSource(
        'schedule:',
        lambda: (
            container.bound(ScheduledTurnContract)
            and container.resolve(ScheduledTurnContract).enabled()
        ),
        _continuations(container).answer,
        unscripted,
    )


class RunContributions(ProviderContract):
    dependencies = (RunProvider,)

    @override
    def __call__(self, container: ContainerContract) -> None:
        container.bind(
            TurnInputs,
            factory=lambda c: TurnInputs(
                c.resolve(DatabaseContract),
                c.resolve(GUIDContract),
                c.resolve(ClockContract),
            ),
        )
        container.bind(TurnInputsContract, factory=lambda c: c.resolve(TurnInputs))
        container.bind(CardQueueContract, factory=lambda c: c.resolve(TurnInputs))
        container.contribute(TurnSource, _schedules)
        container.contribute(TurnSource, _continuations)
        container.contribute(TurnSource, _jobs)
        container.contribute(TurnSource, http_source)
        for spec in run_sections():
            _section(container, spec)
        container.contribute(
            Command,
            lambda c: Command(
                'resume',
                render_text('menu.resume', {}, 'en'),
                resume_handler(
                    lambda: c.resolve(ScheduleServiceContract),
                    lambda: c.resolve(IdentityResolutionServiceContract),
                ),
                description_code='menu.resume',
            ),
        )


class TaskContributions(ProviderContract):
    dependencies = (AgentProvider, ChannelProvider, TaskProvider)

    @override
    def __call__(self, container: ContainerContract) -> None:
        _section(container, TASKS)
        container.contribute(
            Command,
            lambda c: Command(
                'waiting',
                render_text('menu.waiting', {}, 'en'),
                waiting_handler(lambda: c.resolve(TaskServiceContract)),
                description_code='menu.waiting',
            ),
        )
        container.contribute(
            Command,
            lambda c: Command(
                'digest',
                render_text('menu.digest', {}, 'en'),
                digest_handler(
                    lambda: c.resolve(TaskServiceContract),
                    lambda: c.resolve(IdentityResolutionServiceContract),
                ),
                description_code='menu.digest',
            ),
        )
        container.contribute(
            ToolSource,
            lambda c: TaskBriefSource(lambda: c.resolve(TaskServiceContract)),
        )


class BlobContributions(ProviderContract):
    dependencies = (BlobProvider,)

    @override
    def __call__(self, container: ContainerContract) -> None:
        _section(container, BLOBS)


class AssetContributions(ProviderContract):
    dependencies = (AssetsProvider,)

    @override
    def __call__(self, container: ContainerContract) -> None:
        _section(container, ASSETS)


class ChannelContributions(ProviderContract):
    dependencies = (
        AssetContributions,
        ChannelProvider,
        ConversationProvider,
        IdentityProvider,
    )

    @override
    def __call__(self, container: ContainerContract) -> None:
        container.contribute(
            ChannelKind,
            lambda _: ChannelKind('telegram', TelegramChannelConfig),
        )
        container.contribute(
            TurnSource,
            lambda c: TurnSource(
                'telegram:',
                lambda: (
                    c.bound(TelegramChatActor)
                    and any(
                        isinstance(channel, TelegramChannelConfig)
                        for channel in c.resolve(HuginnConfig)
                        .section(CHANNELS)
                        .root.values()
                    )
                ),
                lambda turn: c.resolve(TelegramChatActor).answer(turn),
                # NOTE: only its messages tell what it needs, so the actor holds it durably
                lambda _: True,
            ),
        )
        for spec in channel_sections(lambda: container.resolve(ChannelRegistry)):
            _section(container, spec)

        container.bind(
            ScopedCommandsServiceContract,
            factory=lambda c: ScopedCommands(
                c.resolve(HuginnConfig),
                asset_settings(c.resolve(HuginnConfig)),
                c.resolve(AssetsServiceContract),
                frozenset(c.resolve(CommandRegistry).names()),
                workflows=c.resolve(WorkflowCatalogServiceContract),
                logger=c.resolve(Logger),
            ),
            shared=True,
        )

        handlers = CommandHandlers(
            lambda: container.resolve(IdentityResolutionServiceContract),
            lambda: container.resolve(IdentityLinkingServiceContract),
            lambda: container.resolve(ConversationServiceContract),
            lambda: container.resolve(CommandRegistry),
            lambda: container.resolve(IdentityManagementServiceContract),
            defaults=lambda: config_localization_defaults(
                container.resolve(HuginnConfig),
            ),
            clock=container.resolve(ClockContract),
            interactions=lambda: (
                container.resolve(InteractionServiceContract)
                if container.bound(InteractionServiceContract)
                else None
            ),
        )
        for command in handlers.commands():
            container.contribute(Command, lambda _, command=command: command)


class ConversationContributions(ProviderContract):
    dependencies = (BlobProvider, ConversationProvider)

    @override
    def __call__(self, container: ContainerContract) -> None:
        _section(container, COMPACTION)
        container.contribute(
            BlobReferenceSource,
            lambda c: ConversationBlobReferences(
                c.resolve(GUIDContract),
                c.resolve(ClockContract),
            ),
        )


def library_guards(
    assets: AssetsConfig,
    servers: Mapping[str, MCPServerConfig],
) -> dict[tuple[str, int], BriefGuard]:
    grouped = dict[tuple[str, int], list[MCPAssetSourceConfig]]()
    for source in assets.sources.values():
        if isinstance(source, MCPAssetSourceConfig):
            grouped.setdefault(_library(servers[source.server]), []).append(source)
    return {
        key: BriefGuard.of(
            (
                path
                for source in sources
                for path in (source.brief_path, *source.documents.configured())
                if path
            ),
            frozenset[str].intersection(
                *(
                    frozenset(filter(None, (source.read_tool, source.list_tool)))
                    | frozenset(source.read_only_tools)
                    for source in sources
                ),
            )
            # A tool that writes for anyone here is no read, wherever it was named.
            - MUTATING_TOOLS
            - {source.write_tool for source in sources},
        )
        for key, sources in grouped.items()
    }


def _library(server: MCPServerConfig) -> tuple[str, int]:
    return library_key(server.url.host or '', server.url.port or 0)


def brief_guards(
    assets: AssetsConfig,
    servers: Mapping[str, MCPServerConfig],
) -> dict[str, BriefGuard]:
    guards = library_guards(assets, servers)
    return {
        name: guards[key]
        for name, server in servers.items()
        if (key := _library(server)) in guards
    }


def _dynamic_mcp_source(container: ContainerContract) -> DynamicMCPToolSource:
    config = container.resolve(HuginnConfig)
    return DynamicMCPToolSource(
        container.resolve(MCPClientContract),
        server_documents(container.resolve(DocumentServiceContract)),
        logger=container.resolve(Logger),
        guards=library_guards(
            asset_settings(config),
            config.section(MCP_SERVERS).root,
        ),
        reserved=lambda: _configured_tool_names(config),
    )


def _mcp_tool_source(container: ContainerContract) -> MCPToolSource:
    config = container.resolve(HuginnConfig)
    return MCPToolSource(
        container.resolve(MCPClientContract),
        logger=container.resolve(Logger),
        guards=brief_guards(
            asset_settings(config),
            config.section(MCP_SERVERS).root,
        ),
    )


class MCPContributions(ProviderContract):
    dependencies = (AgentProvider, IdentityProvider, MCPProvider, PermissionProvider)

    @override
    def __call__(self, container: ContainerContract) -> None:
        _section(container, MCP_SERVERS)
        _section(container, DYNAMIC_MCP)
        container.contribute(ToolSource, _mcp_tool_source)
        container.contribute(ToolSource, _dynamic_mcp_source)
        container.bind(
            WorkerToolsContract,
            factory=lambda c: WorkerTools(
                # NOTE: only these sources hold tools a runner may borrow
                lambda: (
                    _mcp_tool_source(c),
                    _dynamic_mcp_source(c),
                    ConfiguredToolSource(
                        c.resolve(HuginnConfig),
                        c.resolve(ToolRegistry),
                        logger=c.resolve(Logger),
                    ),
                ),
                lambda: c.resolve(HuginnConfig),
                lambda: c.resolve(ToolGate) if c.bound(ToolGate) else None,
                reserved=lambda: _configured_tool_names(c.resolve(HuginnConfig)),
                hooks=lambda: c.resolve(EventHooks) if c.bound(EventHooks) else None,
                identities=lambda: c.resolve(IdentityResolutionServiceContract),
            ),
            shared=True,
        )


def _configured_tool_names(config: HuginnConfig) -> frozenset[str]:
    """Every name and kind huginn.yaml gives a built-in; no remote tool takes one."""
    configured = config.sections.get(TOOLS.key)
    if not isinstance(configured, TOOLS.model):
        return frozenset()
    return frozenset(
        {*configured.root, *(tool.kind for tool in configured.root.values())},
    )


class PermissionContributions(ProviderContract):
    dependencies = (PermissionProvider,)

    @override
    def __call__(self, container: ContainerContract) -> None:
        _section(container, PERMISSIONS)
        container.contribute(
            ToolSource,
            lambda c: ConfigDocumentToolSource(
                c.resolve(DocumentServiceContract),
                c.resolve(PermissionGate),
                logger=c.resolve(Logger),
            ),
        )


class SkillContributions(ProviderContract):
    dependencies = (AgentProvider, AssetContributions, SkillsProvider)

    @override
    def __call__(self, container: ContainerContract) -> None:
        _section(container, SKILLS)
        container.contribute(
            ToolSource,
            lambda c: SkillToolSource(
                lambda name: c.resolve(SkillRepositories).get(name),
                effective_skills(c.resolve(HuginnConfig)),
                logger=c.resolve(Logger),
            ),
        )


class ToolContributions(ProviderContract):
    dependencies = (
        AgentProvider,
        BlobProvider,
        RunProvider,
        ToolProvider,
        InteractionProvider,
        TriggerProvider,
        IdentityProvider,
        TaskProvider,
    )

    @override
    def __call__(self, container: ContainerContract) -> None:
        for spec in tool_sections(lambda: container.resolve(ToolRegistry)):
            _section(container, spec)

        container.contribute(
            ToolKind,
            lambda c: ToolKind(
                WebSearchTool,
                WebSearchToolConfig,
                builder=lambda config, _scope: build_websearch(
                    c.resolve(WebSearchRepository),
                    config,
                ),
            ),
        )
        container.contribute(
            ToolKind,
            lambda c: ToolKind(
                BrowserTool,
                BrowserToolConfig,
                builder=lambda config, scope: build_browser(
                    c.resolve(BrowserSessions),
                    config,
                    scope,
                ),
            ),
        )
        container.contribute(
            ToolKind,
            lambda c: ToolKind(
                FetchTool,
                FetchToolConfig,
                builder=lambda config, _scope: build_fetch(
                    c.resolve(HTTPClientContract),
                    config,
                ),
            ),
        )
        container.contribute(
            ToolKind,
            lambda c: ToolKind(
                CreateCallbackTool,
                CallbackToolConfig,
                builder=lambda config, scope: build_create_callback(
                    c.resolve(CallbackServiceContract),
                    c.resolve(ClockContract),
                    config,
                    scope,
                ),
            ),
        )
        container.contribute(
            ToolKind,
            lambda c: ToolKind(
                RunsTool,
                RunsToolConfig,
                builder=lambda config, scope: build_runs(
                    c.resolve(RunServiceContract),
                    config,
                    scope,
                ),
            ),
        )
        container.bind(
            ScheduledTurnContract,
            factory=lambda c: ScheduledTurnRunner(
                lambda: c.resolve(HuginnConfig),
                lambda: (
                    c.resolve(TurnServiceContract)
                    if c.bound(TurnServiceContract)
                    else None
                ),
                runs=lambda: c.resolve(LocalRunsContract),
                identities=lambda: c.resolve(IdentityResolutionServiceContract),
            ),
            shared=True,
        )
        container.contribute(
            ToolKind,
            lambda c: ToolKind(
                SchedulesTool,
                SchedulesToolConfig,
                builder=lambda config, scope: build_schedules(
                    c.resolve(ScheduleServiceContract),
                    config,
                    scope,
                ),
            ),
        )
        container.contribute(
            ToolKind,
            lambda c: ToolKind(
                TasksTool,
                TasksToolConfig,
                builder=lambda config, scope: build_tasks(
                    c.resolve(TaskServiceContract),
                    config,
                    scope,
                ),
            ),
        )
        container.contribute(
            ToolKind,
            lambda c: ToolKind(
                ReplySegmentTool,
                ReplySegmentToolConfig,
                builder=lambda config, scope: build_reply_segment(
                    c.resolve(ChannelNotifierContract),
                    config,
                    scope,
                ),
            ),
        )
        container.contribute(
            ToolKind,
            lambda c: ToolKind(
                PresentOptionsTool,
                PresentOptionsToolConfig,
                builder=lambda config, scope: build_present_options(
                    c.resolve(InteractionServiceContract),
                    config,
                    scope,
                ),
            ),
        )
        container.contribute(
            ToolKind,
            lambda c: ToolKind(
                AskUserTool,
                AskUserToolConfig,
                builder=lambda config, scope: build_ask_user(
                    c.resolve(InteractionServiceContract),
                    config,
                    scope,
                ),
            ),
        )
        container.contribute(
            ToolKind,
            lambda c: ToolKind(
                ProposeActionTool,
                ProposeActionToolConfig,
                builder=lambda config, scope: build_propose_action(
                    c.resolve(InteractionServiceContract),
                    config,
                    scope,
                ),
            ),
        )
        container.contribute(
            ToolKind,
            lambda c: ToolKind(
                ReactTool,
                ReactToolConfig,
                builder=lambda config, scope: build_react(
                    c.resolve(ChannelNotifierContract),
                    config,
                    scope,
                ),
            ),
        )
        container.contribute(
            ToolKind,
            lambda c: ToolKind(
                ReadDocumentTool,
                DocumentToolConfig,
                builder=lambda config, scope: build_read_document(
                    c.resolve(BlobServiceContract),
                    config,
                    scope,
                ),
            ),
        )
        container.contribute(
            ToolKind,
            lambda c: ToolKind(
                ImageTool,
                ImageToolConfig,
                builder=lambda config, _scope: build_images(
                    c.resolve(ImageRepository),
                    c.resolve(ArtifactWriter),
                    config,
                ),
            ),
        )
        container.contribute(
            ToolKind,
            lambda c: ToolKind(
                SpeechTool,
                SpeechToolConfig,
                builder=lambda config, _scope: build_speech(
                    c.resolve(SpeechRepository),
                    c.resolve(ArtifactWriter),
                    config,
                ),
            ),
        )
        container.contribute(
            ToolKind,
            lambda c: ToolKind(
                WriteDocumentTool,
                WritingToolConfig,
                builder=lambda config, _scope: build_write_document(
                    c.resolve(ArtifactWriter),
                    config,
                ),
            ),
        )
        container.contribute(
            ToolSource,
            lambda c: ConfiguredToolSource(
                c.resolve(HuginnConfig),
                c.resolve(ToolRegistry),
                logger=c.resolve(Logger),
            ),
        )


class HookContributions(ProviderContract):
    dependencies = (HooksProvider,)

    @override
    def __call__(self, container: ContainerContract) -> None:
        _section(container, HOOKS)
        _section(container, DOCUMENT_HOOKS)
        container.contribute(
            HookSource,
            lambda c: c.resolve(ConfiguredHookSource),
        )


class SubagentContributions(ProviderContract):
    dependencies = (SubagentsProvider, AssetContributions)

    @override
    def __call__(self, container: ContainerContract) -> None:
        container.contribute(
            ToolSource,
            lambda c: SubagentToolSource(
                c.resolve(AssetsServiceContract),
                asset_settings(c.resolve(HuginnConfig)),
                c.resolve(SubagentServiceContract),
                logger=c.resolve(Logger),
            ),
        )


class WorkflowContributions(ProviderContract):
    dependencies = (WorkflowsProvider,)

    @override
    def __call__(self, container: ContainerContract) -> None:
        _section(container, WORKFLOWS)


class BriefContributions(ProviderContract):
    dependencies = (BriefsProvider, AssetContributions)

    @override
    def __call__(self, container: ContainerContract) -> None:
        container.contribute(
            ToolSource,
            lambda c: BriefToolSource(
                c.resolve(AssetsServiceContract),
                asset_settings(c.resolve(HuginnConfig)),
                c.resolve(MCPClientContract),
                logger=c.resolve(Logger),
            ),
        )


class TriggerContributions(ProviderContract):
    dependencies = (TriggerProvider,)

    @override
    def __call__(self, container: ContainerContract) -> None:
        container.contribute(SectionSpec, lambda _: TRIGGERS)
        container.contribute(TurnSource, trigger_source)
