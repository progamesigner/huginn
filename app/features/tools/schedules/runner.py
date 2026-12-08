from collections.abc import Callable
from typing import override

from app.contracts.channels import (
    ChannelNotifierContract,
    ChannelReplyContract,
    ReplyArtifact,
    ToolPhase,
    TurnEnding,
)
from app.contracts.jobs import JobOrigin, ScheduledTurnContract
from app.core.config.registry import HuginnConfig
from app.features.agents.config import AGENTS
from app.features.agents.contracts import TurnServiceContract
from app.features.agents.entities import RoutingPolicy, TurnPrompt, TurnRequest
from app.features.tools.config import TOOLS


class _ScheduleReply(ChannelReplyContract):
    def __init__(self) -> None:
        self.fragments = list[str]()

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
    async def on_text(self, fragment: str) -> None:
        self.fragments.append(fragment)

    @override
    async def on_tool(self, name: str, phase: ToolPhase) -> None:
        pass

    @override
    async def unfinished(self, ending: TurnEnding) -> None:
        pass


class ScheduledTurnRunner(ScheduledTurnContract):
    """Bridges scheduled native turns from jobs to agents and channel notifiers."""

    def __init__(
        self,
        config: Callable[[], HuginnConfig],
        turns: Callable[[], TurnServiceContract | None],
        notifier: Callable[[], ChannelNotifierContract | None],
    ) -> None:
        self.config = config
        self.turns = turns
        self.notifier = notifier

    @override
    def enabled(self) -> bool:
        tools = self.config().section(TOOLS).root
        return any(
            getattr(tool, 'kind', None) == 'schedules' for tool in tools.values()
        )

    @override
    def accepts(self, agent: str) -> bool:
        return agent in self.config().section(AGENTS).root

    @override
    async def run(
        self,
        agent: str,
        channel: str,
        chat: str,
        prompt: str,
        origin: JobOrigin | None,
    ) -> None:
        turns = self.turns()
        if turns is None:
            return
        reply = _ScheduleReply()
        request = TurnRequest(
            channel=channel,
            chat=chat,
            policy=RoutingPolicy(agent=agent),
            prompts=(
                TurnPrompt(
                    actor=origin.actor if origin is not None else 'schedule',
                    text=prompt,
                    account=origin.account if origin is not None else None,
                    handle=origin.handle if origin is not None else None,
                    memory_scope=origin.memory_scope if origin is not None else None,
                ),
            ),
        )
        await turns.handle(request, reply)
        answer = ''.join(reply.fragments).strip()
        notifier = self.notifier()
        if answer and notifier is not None:
            await notifier.notify(channel, chat, answer)
