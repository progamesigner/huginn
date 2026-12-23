from typing import override

from app.features.channels.providers import ChannelEndpointProvider
from app.features.messages.providers import MessageEndpointProvider
from app.features.probes.providers import ProbesEndpointProvider
from app.features.runs.providers import RunEndpointProvider
from app.features.tasks.providers import TaskEndpointProvider
from app.features.triggers.providers import TriggerEndpointProvider
from lib.container import ContainerContract, ProviderContract

from .telegram import TelegramEndpointProvider


class HuginnEndpointProvider(ProviderContract):
    dependencies = (
        ChannelEndpointProvider,
        RunEndpointProvider,
        MessageEndpointProvider,
        ProbesEndpointProvider,
        TaskEndpointProvider,
        TelegramEndpointProvider,
        TriggerEndpointProvider,
    )

    @override
    def __call__(self, container: ContainerContract) -> None:
        pass
