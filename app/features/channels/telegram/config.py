from collections.abc import Collection, Mapping
from typing import Annotated, Literal, override

from pydantic import Field, HttpUrl, SecretStr

from app.core.config.exceptions import InvalidConfigError
from app.features.agents.config import DiscussionLimits
from app.features.channels.config import ChannelConfig

type TelegramUserId = Annotated[int, Field(gt=0, strict=True)]


class TelegramChannelConfig(ChannelConfig):
    kind: Annotated[Literal['telegram'], Field()]
    token: Annotated[SecretStr, Field()]
    secret_token: Annotated[SecretStr, Field()]
    webhook_base_url: Annotated[HttpUrl | None, Field()] = None
    bot_username: Annotated[str | None, Field(pattern=r'^[A-Za-z0-9_]{1,32}$')] = None
    shared_groups: tuple[Annotated[int, Field(lt=0)], ...] = ()
    group_owner: TelegramUserId | None = None
    group_users: tuple[TelegramUserId, ...] = ()
    discussion_groups: tuple[Annotated[int, Field(lt=0)], ...] = ()
    discussion_rounds: Annotated[int | None, Field(ge=1, strict=True)] = None

    @property
    @override
    def dynamic_groups(self) -> bool:
        return self.group_owner is not None

    def allows_group_user(self, user_id: int) -> bool:
        return self.group_owner is not None and (
            user_id == self.group_owner or user_id in self.group_users
        )

    @override
    def validate_peers(
        self,
        channels: Mapping[str, ChannelConfig],
        limits: DiscussionLimits,
    ) -> None:
        if self.group_users and self.group_owner is None:
            raise InvalidConfigError('Telegram group_users requires group_owner')
        if self.group_owner is not None:
            if self.shared_groups:
                raise InvalidConfigError(
                    'Telegram group_owner cannot be used with shared_groups',
                )
            if not self.bot_username or not self.agent:
                raise InvalidConfigError(
                    'Telegram group_owner requires bot_username and a fixed agent',
                )
            dynamic = [
                c
                for c in channels.values()
                if isinstance(c, TelegramChannelConfig) and c.group_owner is not None
            ]
            if not _distinct_bots(dynamic):
                raise InvalidConfigError(
                    'Telegram group_owner requires distinct bots, usernames and agents',
                )
        if self.discussion_rounds is not None and not limits.allows_rounds(
            self.discussion_rounds,
        ):
            raise InvalidConfigError(
                f'discussion_rounds must be between {limits.min_rounds} and {limits.max_rounds}',
            )
        for group in self.discussion_groups:
            peers = shared_channels(channels, str(group))
            if not peers or next(iter(peers.values())) is not self:
                raise InvalidConfigError(
                    'discussion_groups requires the first bot in a shared group',
                )
        if self.shared_groups and (not self.bot_username or not self.agent):
            raise InvalidConfigError(
                'Telegram shared_groups requires bot_username and a fixed agent',
            )
        for group in self.shared_groups:
            peers = shared_channels(channels, str(group))
            if not limits.allows_agents(len(peers)) or not _distinct_bots(
                peers.values(),
            ):
                raise InvalidConfigError(
                    f'Telegram shared_groups needs {limits.min_agents} to {limits.max_agents} '
                    'distinct bots, usernames and agents',
                )


def _distinct_bots(peers: Collection[TelegramChannelConfig]) -> bool:
    return (
        len({c.agent for c in peers})
        == len({(c.bot_username or '').lower() for c in peers})
        == len({c.token for c in peers})
        == len(peers)
    )


def shared_channels(
    channels: Mapping[str, ChannelConfig],
    chat: str,
) -> dict[str, TelegramChannelConfig]:
    return {
        name: c
        for name, c in channels.items()
        if isinstance(c, TelegramChannelConfig)
        and any(str(group) == chat for group in c.shared_groups)
    }
