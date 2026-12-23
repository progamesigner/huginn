from typing import override

from app.features.agents.providers import AgentProvider
from app.features.auditor.providers import AuditorProvider
from app.features.auth.providers import AuthProvider
from app.features.blobs.providers import BlobProvider
from app.features.channels.providers import ChannelProvider
from app.features.channels.telegram.providers import TelegramProvider
from app.features.conversations.providers import ConversationProvider
from app.features.identities.providers import IdentityProvider
from app.features.interactions.providers import InteractionProvider
from app.features.mcp.providers import MCPProvider
from app.features.messages.providers import MessageProvider
from app.features.notices.catalog import load_catalogs
from app.features.runs.providers import RunProvider
from app.features.skills.providers import SkillsProvider
from app.features.tasks.providers import TaskProvider
from app.features.tools.providers import ToolProvider
from app.features.triggers.providers import TriggerProvider
from lib.container import ContainerContract, ProviderContract

from .contributions import (
    AgentContributions,
    AuthContributions,
    BlobContributions,
    BriefContributions,
    ChannelContributions,
    ConversationContributions,
    CoreContributions,
    HookContributions,
    MCPContributions,
    PermissionContributions,
    RunContributions,
    SkillContributions,
    SubagentContributions,
    TaskContributions,
    ToolContributions,
    TriggerContributions,
    WorkflowContributions,
)
from .identities import IdentityTargetsProvider
from .telegram import TelegramGatewayProvider


class HuginnProvider(ProviderContract):
    dependencies = (
        AgentProvider,
        AuditorProvider,
        AuthProvider,
        BlobProvider,
        ChannelProvider,
        ConversationProvider,
        IdentityProvider,
        IdentityTargetsProvider,
        InteractionProvider,
        RunProvider,
        MCPProvider,
        MessageProvider,
        SkillsProvider,
        TaskProvider,
        TelegramProvider,
        ToolProvider,
        TriggerProvider,
        AgentContributions,
        AuthContributions,
        BlobContributions,
        BriefContributions,
        ChannelContributions,
        ConversationContributions,
        CoreContributions,
        HookContributions,
        RunContributions,
        MCPContributions,
        PermissionContributions,
        SkillContributions,
        SubagentContributions,
        TaskContributions,
        ToolContributions,
        TriggerContributions,
        WorkflowContributions,
        TelegramGatewayProvider,
    )

    @override
    def __call__(self, container: ContainerContract) -> None:
        load_catalogs()
