from dataclasses import dataclass
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

from app.contracts.auth import ApiClient
from app.core.channels import conversation_channel

from .exceptions import AppError, ForbiddenTargetError, NotFoundError


@dataclass(frozen=True)
class Target:
    channel: str
    chat: str | None
    public_channel: str


def resolve_target(
    client: ApiClient,
    channel: str | None,
    chat: str | None,
    external_channels: frozenset[str],
) -> Target:
    bound = client.messages
    if bound is not None:
        if (channel is not None and channel != bound.channel) or (
            chat is not None and chat != bound.chat
        ):
            raise ForbiddenTargetError('API key may not access this target')
        return Target(bound.channel, bound.chat, bound.channel)
    if channel in (None, 'http'):
        return Target(conversation_channel(client), chat, 'http')
    if channel not in external_channels:
        raise ForbiddenTargetError('API key may not access this target')
    return Target(channel, chat, channel)


class TargetScope:
    def __init__(self, client: ApiClient, external_channels: frozenset[str]) -> None:
        self.client, self.external_channels = client, external_channels

    def target(self, channel: str | None = None, chat: str | None = None) -> Target:
        return resolve_target(self.client, channel, chat, self.external_channels)

    def resource(
        self,
        channel: str,
        chat: str,
        agent: str | None = None,
        *,
        not_found: type[AppError] = NotFoundError,
    ) -> Target:
        public = (
            'http'
            if self.client.messages is None
            and channel == conversation_channel(self.client)
            else channel
        )
        try:
            target = self.target(public, chat)
        except ForbiddenTargetError:
            raise not_found('Resource not found') from None
        if target.channel != channel or (
            agent is not None and agent not in self.client.agents
        ):
            raise not_found('Resource not found')
        return target


class TargetRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    channel: Annotated[str, Field(min_length=1, max_length=256)]
    chat: Annotated[str, Field(min_length=1, max_length=256)]
