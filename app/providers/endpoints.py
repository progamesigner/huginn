from typing import override

from app.features.channels.providers import ChannelEndpointProvider
from app.features.conversations.providers import ConversationEndpointProvider
from app.features.jobs.providers import JobEndpointProvider
from app.features.messages.providers import MessageEndpointProvider
from app.features.probes.providers import ProbesEndpointProvider
from app.features.triggers.providers import TriggerEndpointProvider
from lib.container import ContainerContract, ProviderContract

from .telegram import TelegramEndpointProvider


class HuginnEndpointProvider(ProviderContract):
    dependencies = (
        ChannelEndpointProvider,
        ConversationEndpointProvider,
        JobEndpointProvider,
        MessageEndpointProvider,
        ProbesEndpointProvider,
        TelegramEndpointProvider,
        TriggerEndpointProvider,
    )

    @override
    def __call__(self, container: ContainerContract) -> None:
        pass
