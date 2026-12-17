from app.contracts.channels import ChannelError, MessageNotSentError
from app.core.config.registry import HuginnConfig
from app.features.channels.config import CHANNELS
from app.features.interactions.contracts import InteractionServiceContract
from app.features.interactions.entities import Interaction


async def _require_delivery(
    service: InteractionServiceContract,
    interaction: Interaction,
    sent: bool,
    config: HuginnConfig | None,
) -> None:
    if sent and interaction.status != 'cancelled':
        return
    await service.cancel_one(interaction.id)
    if config is not None and (
        CHANNELS.key not in config.sections
        or interaction.channel not in config.section(CHANNELS).root
    ):
        raise ChannelError(f'channel {interaction.channel!r} is not configured')
    raise MessageNotSentError('interaction was not delivered')
