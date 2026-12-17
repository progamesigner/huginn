from typing import override
from uuid import UUID

from app.contracts.channels import (
    ChannelReplyContract,
    ReplyArtifact,
    ToolPhase,
    TurnEnding,
)
from app.core.channels import ReplyDelivery


class TriggerReply(ReplyDelivery, ChannelReplyContract):
    def __init__(self) -> None:
        self.fragments = list[str]()

    @override
    async def bind_events(self, events: tuple[UUID, ...]) -> bool:
        return True

    @override
    async def start(self) -> None:
        pass

    @override
    async def abandon(self) -> None:
        pass

    @override
    async def finish(self) -> None:
        pass

    @override
    async def on_artifact(self, artifact: ReplyArtifact) -> None:
        pass

    @override
    async def on_routed(self, agent: str) -> None:
        pass

    @override
    async def on_run(self, run: UUID) -> None:
        pass

    @override
    async def on_text(self, fragment: str) -> None:
        self.fragments.append(fragment)

    @override
    async def on_tool(self, name: str, phase: ToolPhase) -> None:
        pass

    @override
    async def unfinished(self, ending: TurnEnding) -> None:
        pass
